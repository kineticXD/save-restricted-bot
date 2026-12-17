"""Google Drive & Direct HTTP File Downloader for Waguri.

Commands (authorized users / owner):
    /gdl <Google Drive URL>
    /dl  <Direct HTTP/HTTPS URL> [filename]
"""
from __future__ import annotations

import asyncio
import http.cookiejar
import logging
import os
import re
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import Message

from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb

logger = logging.getLogger(__name__)
DIRECT_MAX_MB = max(10, int(os.environ.get("DIRECT_MAX_MB", "1900") or 1900))
_DL_LOCK = asyncio.Lock()
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"


def extract_gdrive_file_id(url: str) -> str:
    parsed = urlsplit((url or "").strip())
    if "drive.google.com" not in (parsed.hostname or "").lower():
        return ""
    m = re.search(r"/file/d/([A-Za-z0-9_-]{10,})", parsed.path)
    if m:
        return m.group(1)
    qs = parse_qs(parsed.query)
    if qs.get("id"):
        return qs["id"][0].strip()
    return ""


def _filename_from_response(resp, fallback_url: str, custom_name: str = "") -> str:
    if custom_name:
        return re.sub(r'[\\/:*?"<>|]+', "_", custom_name).strip() or "download.bin"
    cd = resp.headers.get("Content-Disposition") or ""
    m_utf = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", cd, re.IGNORECASE)
    if m_utf:
        return re.sub(r'[\\/:*?"<>|]+', "_", unquote(m_utf.group(1))).strip()
    m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.IGNORECASE)
    if m:
        return re.sub(r'[\\/:*?"<>|]+', "_", m.group(1)).strip()
    path_name = Path(urlsplit(fallback_url).path).name
    return re.sub(r'[\\/:*?"<>|]+', "_", unquote(path_name)).strip() or "download.bin"


def _stream_download_sync(url: str, out_dir: Path, custom_name: str, is_gdrive: bool, progress_state: dict) -> Path:
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    opener.addheaders = [("User-Agent", _USER_AGENT)]

    target_url = url
    if is_gdrive:
        fid = extract_gdrive_file_id(url)
        if not fid:
            raise ValueError("Could not extract Google Drive file ID from that URL.")
        target_url = f"https://drive.google.com/uc?export=download&id={fid}&confirm=t"

    resp = opener.open(target_url, timeout=30)
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if is_gdrive and "text/html" in ctype:
        body = resp.read().decode("utf-8", errors="replace")
        m_confirm = re.search(r'confirm=([0-9A-Za-z_]+)', body)
        m_action = re.search(r'action="(https://drive\.usercontent\.google\.com/download[^"]*)"', body)
        fid = extract_gdrive_file_id(url)
        if m_action:
            next_url = m_action.group(1).replace("&amp;", "&")
            resp = opener.open(next_url, timeout=30)
        elif m_confirm and fid:
            resp = opener.open(f"https://drive.google.com/uc?export=download&confirm={m_confirm.group(1)}&id={fid}", timeout=30)
        else:
            raise RuntimeError("Google Drive returned a login/permission page. Make sure sharing is set to 'Anyone with the link'.")

    filename = _filename_from_response(resp, url, custom_name)
    dest = out_dir / filename
    total = int(resp.headers.get("Content-Length") or 0)
    if total and total > DIRECT_MAX_MB * 1024 * 1024:
        raise RuntimeError(f"File too large ({total / (1024*1024):.1f} MB; max {DIRECT_MAX_MB} MB).")

    downloaded = 0
    started = time.monotonic()
    with open(dest, "wb") as fh:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            downloaded += len(chunk)
            if downloaded > DIRECT_MAX_MB * 1024 * 1024:
                raise RuntimeError(f"Exceeded {DIRECT_MAX_MB} MB limit.")
            speed = downloaded / max(0.1, time.monotonic() - started)
            if total > 0:
                progress_state["text"] = f"{downloaded * 100 / total:.1f}% ({downloaded / (1024*1024):.1f}/{total / (1024*1024):.1f} MB) • {speed / (1024*1024):.1f} MB/s"
            else:
                progress_state["text"] = f"{downloaded / (1024*1024):.1f} MB • {speed / (1024*1024):.1f} MB/s"
    return dest


async def _handle_direct(client: Client, message: Message, is_gdrive: bool) -> None:
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        cmd = "/gdl" if is_gdrive else "/dl"
        await message.reply_text(f"Usage: <code>{cmd} &lt;URL&gt;</code>", parse_mode=ParseMode.HTML)
        return
    url = parts[1].strip()
    custom_name = parts[2].strip() if len(parts) > 2 else ""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        await message.reply_text("❌ Provide a valid http:// or https:// URL.")
        return

    actor_id = get_actor_id(message)
    try:
        target_chat, thread_id = await get_destination(message, actor_id, client=client)
    except LookupError as exc:
        await message.reply_text(f"🎯 {exc}")
        return
    if target_chat != message.chat.id and not await ensure_peer(client, target_chat):
        await message.reply_text("❌ The bot cannot access the configured destination.")
        return
    if _DL_LOCK.locked():
        await message.reply_text("⏳ Another direct download is already running.")
        return

    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    await status.update("⏬ Starting download...", force=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-dl-", dir="/tmp"))
    progress_state = {"text": ""}
    try:
        async with _DL_LOCK:
            task = asyncio.create_task(asyncio.to_thread(_stream_download_sync, url, temp_dir, custom_name, is_gdrive, progress_state))
            last = ""
            while not task.done():
                await asyncio.sleep(2.5)
                cur = progress_state.get("text", "")
                if cur and cur != last:
                    last = cur
                    await status.update(f"⏬ {cur}")
            fpath = await task
            progress = _progress_cb(lambda t: status.update(t), f"⬆️ Uploading {fpath.name[:40]}")
            await status.update(f"⬆️ Uploading {fpath.name}...", force=True)
            suffix = fpath.suffix.lower()
            common = {
                "chat_id": target_chat,
                "caption": fpath.name[:1024],
                "parse_mode": ParseMode.DISABLED,
                "message_thread_id": thread_id,
                "progress": progress,
            }
            if suffix in {".mp4", ".mkv", ".mov", ".webm"}:
                await safe_execute(client.send_video, video=str(fpath), supports_streaming=True, **common)
            elif suffix in {".jpg", ".jpeg", ".png", ".webp"}:
                await safe_execute(client.send_photo, photo=str(fpath), **common)
            else:
                await safe_execute(client.send_document, document=str(fpath), **common)
            await status.update(f"✅ Uploaded: {fpath.name}", force=True)
    except Exception as exc:
        logger.exception("Direct/GDrive download failed")
        await status.update(f"❌ Download failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("gdl") & authorized_filter())
async def gdl_command(client: Client, message: Message):
    await _handle_direct(client, message, is_gdrive=True)


@Client.on_message(filters.command("dl") & authorized_filter())
async def dl_command(client: Client, message: Message):
    await _handle_direct(client, message, is_gdrive=False)

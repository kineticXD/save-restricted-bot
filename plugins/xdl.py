"""X / Twitter Video, GIF & Multi-Photo Downloader for Waguri.

Commands (authorized users / owner):
    /xdl <X/Twitter URL>     (aliases: /twitter, /x)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import InputMediaPhoto, InputMediaVideo, Message

from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb

logger = logging.getLogger(__name__)

_X_HOSTS = (
    "x.com",
    "twitter.com",
    "mobile.twitter.com",
    "fxtwitter.com",
    "vxtwitter.com",
    "fixupx.com",
    "nitter.net",
)
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"
XDL_TIMEOUT = max(10, int(os.environ.get("XDL_TIMEOUT", "25") or 25))
_XDL_LOCK = asyncio.Lock()


def validate_x_url(value: str) -> str:
    candidate = (value or "").strip().strip("<>[](){}.,;\"'")
    if not candidate:
        raise ValueError("Send an X/Twitter URL after <code>/xdl</code>.")
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate
    parsed = urlsplit(candidate)
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = any(host == h or host.endswith("." + h) for h in _X_HOSTS)
    if parsed.scheme not in {"http", "https"} or not allowed or "/status/" not in parsed.path:
        raise ValueError("Only X/Twitter status links (containing <code>/status/</code>) are supported.")
    return candidate


def extract_status_id(url: str) -> str:
    m = re.search(r"/status/(\d+)", url)
    return m.group(1) if m else ""


def parse_fxtwitter_payload(payload: object) -> tuple[str, list[tuple[str, str]]]:
    """Return (caption, [(kind, url), ...]) from api.fxtwitter.com JSON."""
    if not isinstance(payload, dict):
        return "", []
    tweet = payload.get("tweet") or {}
    if not isinstance(tweet, dict):
        return "", []
    author = (tweet.get("author") or {}).get("screen_name") or ""
    text = str(tweet.get("text") or "").strip()
    caption = f"@{author}: {text}".strip(": ") if author else text

    media_items: list[tuple[str, str]] = []
    media = tweet.get("media") or {}
    if isinstance(media, dict):
        for entry in media.get("all") or media.get("photos") or media.get("videos") or []:
            if not isinstance(entry, dict):
                continue
            m_type = str(entry.get("type") or "").lower()
            m_url = str(entry.get("url") or "").strip()
            if not m_url:
                continue
            if m_type in {"video", "gif"}:
                media_items.append(("video", m_url))
            else:
                media_items.append(("photo", m_url))
    return caption[:1000], media_items


def _fetch_fxtwitter_sync(url: str) -> tuple[str, list[tuple[str, str]]]:
    sid = extract_status_id(url)
    if not sid:
        return "", []
    api_url = f"https://api.fxtwitter.com/status/{sid}"
    req = urllib.request.Request(api_url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=XDL_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    return parse_fxtwitter_payload(data)


def _download_binary_sync(url: str, dest: Path) -> Path:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=XDL_TIMEOUT) as resp, open(dest, "wb") as fh:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            fh.write(chunk)
    return dest


def _ytdlp_fallback_sync(url: str, out_dir: Path) -> Path | None:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--no-colors", "--force-ipv4",
        "--socket-timeout", "15",
        "-o", str(out_dir / "x_%(id)s.%(ext)s"),
        url,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        return None
    if proc.returncode != 0:
        return None
    candidates = [f for f in out_dir.iterdir() if f.is_file() and f.suffix.lower() in {".mp4", ".mkv", ".webm", ".jpg", ".png"}]
    return max(candidates, key=lambda f: f.stat().st_size) if candidates else None


@Client.on_message(filters.command(["xdl", "twitter", "x"]) & authorized_filter())
async def xdl_command(client: Client, message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.reply_text("Usage: <code>/xdl &lt;X/Twitter link&gt;</code>", parse_mode=ParseMode.HTML)
        return
    try:
        url = validate_x_url(parts[1])
    except ValueError as exc:
        await message.reply_text(str(exc), parse_mode=ParseMode.HTML)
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

    if _XDL_LOCK.locked():
        await message.reply_text("⏳ Another X/Twitter download is already running.")
        return

    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    await status.update("🔎 Fetching X/Twitter media...", force=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-xdl-", dir="/tmp"))
    try:
        async with _XDL_LOCK:
            caption = ""
            items: list[tuple[str, str]] = []
            try:
                caption, items = await asyncio.to_thread(_fetch_fxtwitter_sync, url)
            except Exception as exc:
                logger.warning("fxtwitter API failed (%s); falling back to yt-dlp", exc)

            if items:
                downloaded: list[tuple[str, Path]] = []
                for idx, (kind, m_url) in enumerate(items[:10], start=1):
                    ext = ".mp4" if kind == "video" else ".jpg"
                    dest = temp_dir / f"x_{idx}{ext}"
                    await asyncio.to_thread(_download_binary_sync, m_url, dest)
                    downloaded.append((kind, dest))

                if len(downloaded) == 1:
                    kind, fpath = downloaded[0]
                    progress = _progress_cb(lambda t: status.update(t), "⬆️ Uploading X media")
                    await status.update("⬆️ Uploading X/Twitter media...", force=True)
                    if kind == "video":
                        await safe_execute(client.send_video, chat_id=target_chat, video=str(fpath), caption=caption, parse_mode=ParseMode.DISABLED, supports_streaming=True, message_thread_id=thread_id, progress=progress)
                    else:
                        await safe_execute(client.send_photo, chat_id=target_chat, photo=str(fpath), caption=caption, parse_mode=ParseMode.DISABLED, message_thread_id=thread_id, progress=progress)
                else:
                    album = []
                    for i, (kind, fpath) in enumerate(downloaded):
                        cap = caption if i == 0 else ""
                        if kind == "video":
                            album.append(InputMediaVideo(media=str(fpath), caption=cap, parse_mode=ParseMode.DISABLED))
                        else:
                            album.append(InputMediaPhoto(media=str(fpath), caption=cap, parse_mode=ParseMode.DISABLED))
                    await status.update(f"⬆️ Uploading album ({len(album)} items)...", force=True)
                    await safe_execute(client.send_media_group, chat_id=target_chat, media=album, message_thread_id=thread_id)
                await status.update(f"✅ Uploaded {len(downloaded)} X/Twitter item(s).", force=True)
                return

            await status.update("⏬ Trying yt-dlp fallback for X/Twitter...", force=True)
            fpath = await asyncio.to_thread(_ytdlp_fallback_sync, url, temp_dir)
            if not fpath:
                await status.update("❌ Could not extract media from that X/Twitter link.", force=True)
                return
            await safe_execute(client.send_video, chat_id=target_chat, video=str(fpath), caption=caption or fpath.stem, parse_mode=ParseMode.DISABLED, supports_streaming=True, message_thread_id=thread_id)
            await status.update(f"✅ Uploaded X/Twitter video: {fpath.name}", force=True)
    except Exception as exc:
        logger.exception("/xdl failed")
        await status.update(f"❌ X/Twitter download failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

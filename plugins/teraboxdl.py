"""TeraBox file & video downloader for Waguri.

Commands (authorized users / owner):
    /terabox <TeraBox URL>        (aliases: /teraboxdl, /tb)
    /setteraboxcookie <ndus=...>  (save optional TeraBox ndus cookie)
    /clearteraboxcookie           (remove saved TeraBox cookie)
    /teraboxstatus                (check TeraBox downloader readiness)
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb

logger = logging.getLogger(__name__)

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
TERABOX_COOKIE_FILE = Path(os.environ.get("TERABOX_COOKIE_FILE", str(DATA_DIR / "terabox_cookie.txt")))
TERABOX_API_URL = os.environ.get("TERABOX_API_URL", "").strip()
TERABOX_TIMEOUT = max(10, int(os.environ.get("TERABOX_TIMEOUT", "30") or 30))
TERABOX_MAX_MB = max(10, int(os.environ.get("TERABOX_MAX_MB", "1900") or 1900))

_DOWNLOAD_LOCK = asyncio.Lock()
_COOKIE_LOCK = threading.Lock()
_TERABOX_CANCEL_EVENTS: dict[int, asyncio.Event] = {}
_PENDING_TERABOX_JOBS: dict[str, tuple[int, str, list[dict], float]] = {}
_PENDING_TTL_SECONDS = 900.0

_TERABOX_HOSTS = (
    "terabox.com",
    "1024terabox.com",
    "teraboxapp.com",
    "terabox.app",
    "teraboxlink.com",
    "terasharelink.com",
    "teraboxurl.com",
    "freeterabox.com",
    "4funbox.com",
    "mirrobox.com",
    "nephobox.com",
    "momerybox.com",
    "tibibox.com",
    "1024tera.com",
    "terafileshare.com",
)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class TeraBoxDownloadFailed(RuntimeError):
    """Raised when a TeraBox link cannot be resolved or downloaded."""


def _prune_pending() -> None:
    now = time.time()
    expired = [k for k, (_, _, _, ts) in _PENDING_TERABOX_JOBS.items() if now - ts > _PENDING_TTL_SECONDS]
    for k in expired:
        _PENDING_TERABOX_JOBS.pop(k, None)


def _format_size(num_bytes: int) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{size:.1f} GB"


def _normalize_cookie(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if "ndus=" in text:
        return text
    return f"ndus={text}"


def _load_terabox_cookie() -> str:
    env_val = os.environ.get("TERABOX_COOKIE", "").strip()
    if env_val:
        return _normalize_cookie(env_val)
    with _COOKIE_LOCK:
        if TERABOX_COOKIE_FILE.is_file():
            try:
                return _normalize_cookie(TERABOX_COOKIE_FILE.read_text(encoding="utf-8"))
            except OSError:
                return ""
    return ""


def _save_terabox_cookie(raw: str) -> str:
    cookie = _normalize_cookie(raw)
    if not cookie:
        raise ValueError("Cookie cannot be empty.")
    with _COOKIE_LOCK:
        TERABOX_COOKIE_FILE.parent.mkdir(parents=True, exist_ok=True)
        TERABOX_COOKIE_FILE.write_text(cookie, encoding="utf-8")
    return cookie


def _clear_terabox_cookie() -> None:
    with _COOKIE_LOCK:
        TERABOX_COOKIE_FILE.unlink(missing_ok=True)


def validate_terabox_url(value: str) -> str:
    candidate = (value or "").strip().strip("<>[](){}.,;\"'")
    if not candidate:
        raise ValueError("Send a TeraBox URL after the command (e.g. <code>/terabox https://1024terabox.com/s/...</code>).")
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise ValueError("That URL is not valid.") from exc
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = any(host == h or host.endswith("." + h) for h in _TERABOX_HOSTS)
    if parsed.scheme not in {"http", "https"} or not allowed or not parsed.path or parsed.path == "/":
        raise ValueError("Only TeraBox share links (terabox.com, 1024terabox.com, teraboxapp.com, etc.) are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing login credentials are not accepted.")
    return candidate


def extract_surl(url: str) -> str:
    """Extract the TeraBox shorturl/surl token from a share link."""
    parsed = urlsplit(url)
    qs = parse_qs(parsed.query)
    if "surl" in qs and qs["surl"]:
        surl = qs["surl"][0].strip()
        return surl[1:] if surl.startswith("1") and len(surl) > 1 else surl
    m = re.search(r"/s/1([A-Za-z0-9_-]+)", parsed.path)
    if m:
        return m.group(1)
    m2 = re.search(r"/s/([A-Za-z0-9_-]+)", parsed.path)
    if m2:
        return m2.group(1)
    return ""


def _http_get_text(url: str, headers: dict[str, str], timeout: int = TERABOX_TIMEOUT) -> tuple[str, str]:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        body = resp.read().decode("utf-8", errors="replace")
        return final_url, body


def _parse_files_from_api_payload(payload: object) -> list[dict]:
    """Normalize file entries from either TeraBox share/list or a resolver JSON response."""
    items: list[dict] = []
    raw_list: list = []
    if isinstance(payload, dict):
        if isinstance(payload.get("list"), list):
            raw_list = payload["list"]
        elif isinstance(payload.get("files"), list):
            raw_list = payload["files"]
        elif isinstance(payload.get("data"), list):
            raw_list = payload["data"]
        elif payload.get("direct_link") or payload.get("download_link") or payload.get("dlink"):
            raw_list = [payload]
    elif isinstance(payload, list):
        raw_list = payload

    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        if int(entry.get("isdir") or 0) == 1:
            continue
        dlink = str(
            entry.get("dlink")
            or entry.get("direct_link")
            or entry.get("download_link")
            or entry.get("downloadUrl")
            or entry.get("link")
            or ""
        ).strip()
        name = str(
            entry.get("server_filename")
            or entry.get("file_name")
            or entry.get("filename")
            or entry.get("name")
            or "terabox_file"
        ).strip()
        try:
            size = int(entry.get("size") or entry.get("sizebytes") or 0)
        except (TypeError, ValueError):
            size = 0
        thumb = ""
        thumbs = entry.get("thumbs")
        if isinstance(thumbs, dict):
            thumb = str(thumbs.get("url3") or thumbs.get("url2") or thumbs.get("url1") or "").strip()
        elif isinstance(entry.get("thumb"), str):
            thumb = entry["thumb"].strip()
        if name or dlink:
            items.append({
                "name": name,
                "size": size,
                "dlink": dlink,
                "thumb": thumb,
                "path": str(entry.get("path") or ""),
                "fs_id": entry.get("fs_id"),
            })
    return items


def _resolve_via_custom_api(url: str) -> list[dict]:
    if not TERABOX_API_URL:
        return []
    sep = "&" if "?" in TERABOX_API_URL else "?"
    api_url = f"{TERABOX_API_URL}{sep}url={urllib.parse.quote(url, safe='')}"
    headers = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    _, body = _http_get_text(api_url, headers=headers)
    data = json.loads(body)
    return _parse_files_from_api_payload(data)


def _resolve_via_terabox_share(url: str, cookie: str) -> list[dict]:
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if cookie:
        headers["Cookie"] = cookie

    final_url, html_text = _http_get_text(url, headers=headers)
    surl = extract_surl(final_url) or extract_surl(url)
    if not surl:
        raise TeraBoxDownloadFailed("Could not extract TeraBox share ID (surl) from that link.")

    parsed = urlsplit(final_url)
    base_origin = f"{parsed.scheme}://{parsed.netloc}"

    js_token = ""
    for pat in (
        r'fn%28%22([A-F0-9a-f]+)%22%29',
        r'jsToken\s*=\s*["\']([A-Za-z0-9]+)["\']',
        r'"jsToken"\s*:\s*"([A-Za-z0-9]+)"',
    ):
        m = re.search(pat, html_text)
        if m:
            js_token = m.group(1)
            break

    dp_match = re.search(r'dp-logid=([0-9]+)', html_text)
    dp_logid = dp_match.group(1) if dp_match else ""

    api_params = {
        "app_id": "250528",
        "web": "1",
        "channel": "dubox",
        "clienttype": "0",
        "shorturl": surl,
        "root": "1",
    }
    if js_token:
        api_params["jsToken"] = js_token
    if dp_logid:
        api_params["dp-logid"] = dp_logid

    list_url = f"{base_origin}/share/list?{urllib.parse.urlencode(api_params)}"
    api_headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Referer": final_url,
        "X-Requested-With": "XMLHttpRequest",
    }
    if cookie:
        api_headers["Cookie"] = cookie

    _, list_body = _http_get_text(list_url, headers=api_headers)
    payload = json.loads(list_body)
    errno = payload.get("errno", 0)
    if errno not in (0, None):
        if errno == 400141 or errno == 105:
            raise TeraBoxDownloadFailed(
                "TeraBox asked for verification/login cookie. Set your cookie with "
                "<code>/setteraboxcookie &lt;ndus&gt;</code> (or set <code>TERABOX_COOKIE</code> env var)."
            )
        raise TeraBoxDownloadFailed(f"TeraBox API returned error code {errno}.")

    files = _parse_files_from_api_payload(payload)
    # If root contained only a subfolder, fetch one level down
    if not files and isinstance(payload.get("list"), list):
        for entry in payload["list"]:
            if isinstance(entry, dict) and int(entry.get("isdir") or 0) == 1 and entry.get("path"):
                sub_params = dict(api_params)
                sub_params.pop("root", None)
                sub_params["dir"] = entry["path"]
                sub_url = f"{base_origin}/share/list?{urllib.parse.urlencode(sub_params)}"
                _, sub_body = _http_get_text(sub_url, headers=api_headers)
                sub_payload = json.loads(sub_body)
                files.extend(_parse_files_from_api_payload(sub_payload))
    return files


def _resolve_terabox_files_sync(url: str) -> list[dict]:
    errors: list[str] = []
    if TERABOX_API_URL:
        try:
            files = _resolve_via_custom_api(url)
            if files and any(f.get("dlink") for f in files):
                return files
        except Exception as exc:
            errors.append(f"Custom API: {exc}")

    cookie = _load_terabox_cookie()
    try:
        files = _resolve_via_terabox_share(url, cookie)
        if files and any(f.get("dlink") for f in files):
            return files
        if files:
            errors.append("Found file metadata but TeraBox withheld the direct download link (cookie required).")
    except Exception as exc:
        errors.append(str(exc))

    hint = (
        "Could not resolve a direct download link from TeraBox.\n"
        + "\n".join(f"• {e}" for e in errors[:3])
        + "\n\nTip: Run <code>/setteraboxcookie &lt;your_ndus_cookie&gt;</code> or set <code>TERABOX_API_URL</code>."
    )
    raise TeraBoxDownloadFailed(hint)


def _download_file_sync(
    dlink: str,
    dest_path: Path,
    cookie: str,
    progress_state: dict,
    cancel_event: asyncio.Event,
) -> Path:
    headers = {
        "User-Agent": _USER_AGENT,
        "Referer": "https://www.terabox.com/",
    }
    if cookie:
        headers["Cookie"] = cookie

    req = urllib.request.Request(dlink, headers=headers)
    with urllib.request.urlopen(req, timeout=TERABOX_TIMEOUT) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        if total and total > TERABOX_MAX_MB * 1024 * 1024:
            raise TeraBoxDownloadFailed(f"File is too large ({_format_size(total)}; max {TERABOX_MAX_MB} MB).")
        downloaded = 0
        started = time.monotonic()
        with open(dest_path, "wb") as fh:
            while True:
                if cancel_event.is_set():
                    raise RuntimeError("TeraBox download cancelled by user.")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                if downloaded > TERABOX_MAX_MB * 1024 * 1024:
                    raise TeraBoxDownloadFailed(f"Downloaded file exceeded {TERABOX_MAX_MB} MB limit.")
                elapsed = max(0.1, time.monotonic() - started)
                speed = downloaded / elapsed
                if total > 0:
                    pct = downloaded * 100.0 / total
                    progress_state["text"] = f"Downloading {pct:.1f}% ({_format_size(downloaded)} / {_format_size(total)}) • {_format_size(int(speed))}/s"
                else:
                    progress_state["text"] = f"Downloading {_format_size(downloaded)} • {_format_size(int(speed))}/s"
    return dest_path


async def _send_downloaded_item(
    client: Client,
    target_chat: int,
    thread_id: int | None,
    file_path: Path,
    orig_name: str,
    status_box: StatusBox,
) -> None:
    suffix = file_path.suffix.lower()

    async def on_upload(text: str):
        await status_box.update(text)

    progress = _progress_cb(on_upload, f"⬆️ Uploading {orig_name[:40]}")
    caption = orig_name[:1024]
    common = {
        "chat_id": target_chat,
        "caption": caption,
        "parse_mode": ParseMode.DISABLED,
        "message_thread_id": thread_id,
        "progress": progress,
    }
    if suffix in {".mp4", ".mkv", ".mov", ".webm"}:
        await safe_execute(client.send_video, video=str(file_path), supports_streaming=True, **common)
    elif suffix in {".jpg", ".jpeg", ".png", ".webp"}:
        await safe_execute(client.send_photo, photo=str(file_path), **common)
    elif suffix in {".mp3", ".m4a", ".opus", ".wav", ".flac"}:
        await safe_execute(client.send_audio, audio=str(file_path), **common)
    else:
        await safe_execute(client.send_document, document=str(file_path), **common)


async def _run_terabox_download(
    client: Client,
    reply_fn,
    src_msg: Message,
    actor_id: int,
    items: list[dict],
) -> None:
    try:
        target_chat, thread_id = await get_destination(src_msg, actor_id, client=client)
    except LookupError as exc:
        await reply_fn(f"🎯 {exc}")
        return

    if target_chat != src_msg.chat.id and not await ensure_peer(client, target_chat):
        await reply_fn("❌ The bot cannot access the configured destination.")
        return

    if _DOWNLOAD_LOCK.locked():
        await reply_fn("⏳ Another TeraBox download is already running. Please wait.")
        return

    cancel_ev = asyncio.Event()
    _TERABOX_CANCEL_EVENTS[actor_id] = cancel_ev
    status_box = StatusBox(
        None,
        reply_fn,
        owner_key=actor_id,
        markup_fn=lambda: InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Cancel", callback_data=f"tb_cancel:{actor_id}")]]),
    )
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-tb-", dir="/tmp"))
    cookie = _load_terabox_cookie()
    try:
        async with _DOWNLOAD_LOCK:
            uploaded = 0
            for idx, item in enumerate(items, start=1):
                if cancel_ev.is_set():
                    raise RuntimeError("TeraBox download cancelled by user.")
                dlink = str(item.get("dlink") or "").strip()
                if not dlink:
                    continue
                raw_name = str(item.get("name") or f"terabox_{idx}")
                safe_name = re.sub(r'[\\/:*?"<>|]+', "_", raw_name).strip() or f"terabox_{idx}"
                dest_path = temp_dir / safe_name
                progress_state = {"text": f"Starting {safe_name} ({idx}/{len(items)})..."}
                await status_box.update(f"⏬ [{idx}/{len(items)}] Starting {safe_name}...", force=True)

                dl_task = asyncio.create_task(
                    asyncio.to_thread(_download_file_sync, dlink, dest_path, cookie, progress_state, cancel_ev)
                )
                last_txt = ""
                while not dl_task.done():
                    await asyncio.sleep(2.5)
                    cur = progress_state.get("text", "")
                    if cur and cur != last_txt:
                        last_txt = cur
                        await status_box.update(f"⏬ [{idx}/{len(items)}] {cur}")
                await dl_task

                await status_box.update(f"⬆️ [{idx}/{len(items)}] Uploading {safe_name}...", force=True)
                await _send_downloaded_item(client, target_chat, thread_id, dest_path, raw_name, status_box)
                dest_path.unlink(missing_ok=True)
                uploaded += 1

            status_box.markup_fn = None
            await status_box.update(f"✅ TeraBox complete! Uploaded {uploaded}/{len(items)} file(s).", force=True)
    except Exception as exc:
        status_box.markup_fn = None
        logger.exception("TeraBox download failed")
        await status_box.update(f"❌ TeraBox failed: {str(exc)[:600]}", force=True)
    finally:
        _TERABOX_CANCEL_EVENTS.pop(actor_id, None)
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command(["terabox", "teraboxdl", "tb"]) & authorized_filter())
async def terabox_command(client: Client, message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.reply_text(
            "📦 <b>TeraBox Downloader</b>\n\n"
            "Usage: <code>/terabox &lt;TeraBox link&gt;</code>\n"
            "Optional cookie (recommended for reliability):\n"
            "<code>/setteraboxcookie &lt;ndus_cookie&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    try:
        url = validate_terabox_url(parts[1])
    except ValueError as exc:
        await message.reply_text(str(exc), parse_mode=ParseMode.HTML)
        return

    actor_id = get_actor_id(message)
    status = await message.reply_text("🔎 Resolving TeraBox link...")
    try:
        files = await asyncio.to_thread(_resolve_terabox_files_sync, url)
    except Exception as exc:
        await status.edit_text(f"❌ {str(exc)[:700]}", parse_mode=ParseMode.HTML)
        return

    downloadable = [f for f in files if f.get("dlink")]
    if not downloadable:
        await status.edit_text("❌ No downloadable files found in that TeraBox link.")
        return

    if len(downloadable) == 1:
        await status.delete()
        await _run_terabox_download(client, message.reply_text, message, actor_id, downloadable)
        return

    _prune_pending()
    token = hashlib.sha256(f"{actor_id}:{url}:{time.time()}".encode()).hexdigest()[:12]
    _PENDING_TERABOX_JOBS[token] = (actor_id, url, downloadable, time.time())
    rows = []
    for idx, f in enumerate(downloadable[:8]):
        label = f"{f['name'][:28]} ({_format_size(f['size'])})"
        rows.append([InlineKeyboardButton(label, callback_data=f"tb_pick:{token}:{idx}")])
    rows.append([
        InlineKeyboardButton(f"📦 Download All ({len(downloadable)})", callback_data=f"tb_pick:{token}:all"),
        InlineKeyboardButton("🛑 Cancel", callback_data=f"tb_pick:{token}:cancel"),
    ])
    await status.edit_text(
        f"📦 <b>Found {len(downloadable)} file(s) in TeraBox link:</b>",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode=ParseMode.HTML,
    )


@Client.on_callback_query(authorized_filter() & filters.regex(r"^tb_pick:"))
async def terabox_picker_callback(client: Client, query: CallbackQuery):
    _, token, choice = query.data.split(":", 2)
    entry = _PENDING_TERABOX_JOBS.pop(token, None)
    if not entry:
        await query.answer("This menu expired. Send the /terabox link again.", show_alert=True)
        return
    owner_id, _url, files, _ts = entry
    if get_actor_id(query) != owner_id:
        await query.answer("Only the requester can choose.", show_alert=True)
        return
    await query.answer()
    if choice == "cancel":
        await query.message.edit_text("🛑 TeraBox download cancelled.")
        return
    selected = files if choice == "all" else [files[int(choice)]]
    await query.message.delete()

    async def _send_reply(text: str, **kwargs):
        return await client.send_message(query.message.chat.id, text, **kwargs)

    await _run_terabox_download(client, _send_reply, query.message, owner_id, selected)


@Client.on_callback_query(authorized_filter() & filters.regex(r"^tb_cancel:"))
async def terabox_cancel_callback(client: Client, query: CallbackQuery):
    target_uid = int(query.data.split(":", 1)[1])
    if get_actor_id(query) != target_uid:
        await query.answer("Only the requester can cancel.", show_alert=True)
        return
    ev = _TERABOX_CANCEL_EVENTS.get(target_uid)
    if ev:
        ev.set()
        await query.answer("Cancellation requested.")
    else:
        await query.answer("Download already finished.")


@Client.on_message(filters.command("setteraboxcookie") & authorized_filter())
async def set_terabox_cookie_command(client: Client, message: Message):
    raw = (message.text or "").partition(" ")[2].strip()
    if not raw:
        await message.reply_text(
            "Usage: <code>/setteraboxcookie &lt;ndus_value&gt;</code>\n"
            "You can grab the <code>ndus</code> cookie from your browser DevTools while logged into terabox.com.",
            parse_mode=ParseMode.HTML,
        )
        return
    try:
        _save_terabox_cookie(raw)
        await message.reply_text("✅ TeraBox cookie saved! It will be used for future <code>/terabox</code> downloads.", parse_mode=ParseMode.HTML)
    except ValueError as exc:
        await message.reply_text(f"❌ {exc}")


@Client.on_message(filters.command("clearteraboxcookie") & authorized_filter())
async def clear_terabox_cookie_command(client: Client, message: Message):
    _clear_terabox_cookie()
    await message.reply_text("✅ Saved TeraBox cookie cleared.")


@Client.on_message(filters.command("teraboxstatus") & authorized_filter())
async def terabox_status_command(client: Client, message: Message):
    cookie_set = "Configured ✅" if _load_terabox_cookie() else "Not set (optional, recommended)"
    api_set = "Configured ✅" if TERABOX_API_URL else "Not set (using direct share API)"
    await message.reply_text(
        "📦 <b>TeraBox Downloader Status</b>\n\n"
        f"• <b>Cookie (ndus):</b> {cookie_set}\n"
        f"• <b>Custom Resolver API:</b> {api_set}\n"
        f"• <b>Max file size:</b> {TERABOX_MAX_MB} MB\n"
        "• <b>Usage:</b> <code>/terabox &lt;link&gt;</code>",
        parse_mode=ParseMode.HTML,
    )

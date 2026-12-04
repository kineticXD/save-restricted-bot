"""Pinterest Video, Image & Idea-Pin downloader for Waguri.

Commands (authorized users / owner):
    /pindl <Pinterest URL>
    /pin <Pinterest URL>
    /pinstatus
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import shutil
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb

try:
    import yt_dlp
except Exception:
    yt_dlp = None

logger = logging.getLogger(__name__)

PIN_SOCKET_TIMEOUT = max(10, int(os.environ.get("PIN_SOCKET_TIMEOUT", "25") or 25))
_DOWNLOAD_LOCK = asyncio.Lock()
_PINDL_CANCEL_EVENTS: dict[int, asyncio.Event] = {}

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class PinterestDownloadFailed(RuntimeError):
    """Raised when a Pinterest download fails."""


def validate_pinterest_url(value: str) -> str:
    candidate = (value or "").strip().strip("<>[](){}.,;\"'")
    if not candidate:
        raise ValueError("Send a Pinterest URL after the command (e.g. <code>/pindl https://pin.it/...</code>).")
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise ValueError("That URL is not valid.") from exc
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = (
        host == "pin.it"
        or host == "pinterest.com"
        or host.endswith(".pinterest.com")
        or host.startswith("pinterest.")
        or ".pinterest." in host
    )
    if parsed.scheme not in {"http", "https"} or not allowed or not parsed.path or parsed.path == "/":
        raise ValueError("Only Pinterest pin and pin.it links are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing login credentials are not accepted.")
    return candidate


def _extract_pinterest_media_from_html(page_html: str) -> tuple[str, list[tuple[str, str]]]:
    """Extract (title, [(kind, url), ...]) from Pinterest HTML/JSON."""
    title = "Pinterest Pin"
    media: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(kind: str, u: str) -> None:
        clean = html.unescape(u).replace("\\u0026", "&").replace("\\/", "/").strip()
        if clean.startswith("http") and clean not in seen:
            seen.add(clean)
            media.append((kind, clean))

    # 1. Look for MP4 video streams in embedded JSON / meta tags
    for m in re.finditer(r'"url"\s*:\s*"(https:[^"]+\.mp4[^"]*)"', page_html):
        _add("video", m.group(1))
    for m in re.finditer(
        r'<meta[^>]+property=["\']og:video(?::secure_url)?["\'][^>]+content=["\']([^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    ):
        _add("video", m.group(1))

    # 2. Look for high-res images (originals -> 736x -> og:image)
    if not media:
        for m in re.finditer(r'https://i\.pinimg\.com/originals/[^"\'\\\s<>]+?\.(?:jpg|jpeg|png|webp|gif)', page_html, re.IGNORECASE):
            _add("photo", m.group(0))
    if not media:
        for m in re.finditer(
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            page_html,
            re.IGNORECASE,
        ):
            img_u = m.group(1)
            # Upgrade 736x/564x/236x to originals when possible, keep fallback
            _add("photo", re.sub(r"/\d+x/", "/originals/", img_u) if "/i.pinimg.com/" in img_u else img_u)
            if "/i.pinimg.com/" in img_u and img_u not in seen:
                _add("photo", img_u)
    if not media:
        for m in re.finditer(r'https://i\.pinimg\.com/736x/[^"\'\\\s<>]+?\.(?:jpg|jpeg|png|webp)', page_html, re.IGNORECASE):
            _add("photo", m.group(0))

    title_m = re.search(
        r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    )
    if title_m:
        title = html.unescape(title_m.group(1)).strip()

    return title, media


def _resolve_redirects(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=PIN_SOCKET_TIMEOUT) as resp:
        return resp.geturl()


def _download_pinterest_sync(
    url: str,
    output_dir: Path,
    cancel_event: asyncio.Event,
    progress_state: dict[str, str],
) -> tuple[dict, list[tuple[Path, dict]]]:
    resolved_url = url
    if "pin.it" in url.lower():
        try:
            resolved_url = _resolve_redirects(url)
        except Exception:
            resolved_url = url

    # 1. Try yt-dlp first (handles Pinterest videos & video Idea Pins)
    if yt_dlp is not None:
        def _hook(d: dict) -> None:
            if cancel_event.is_set():
                raise yt_dlp.utils.DownloadError("Cancelled by user.")
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                if total > 0:
                    progress_state["text"] = f"Downloading Pinterest video: {downloaded / total * 100:.1f}%"
                else:
                    progress_state["text"] = f"Downloading Pinterest video: {downloaded / (1024*1024):.1f} MB"

        opts = {
            "outtmpl": str(output_dir / "%(autonumber)03d_%(id)s.%(ext)s"),
            "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/best",
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": PIN_SOCKET_TIMEOUT,
            "retries": 3,
            "progress_hooks": [_hook],
            "http_headers": {"User-Agent": _USER_AGENT},
        }
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(resolved_url, download=True)
            if isinstance(info, dict):
                media_exts = {".mp4", ".mkv", ".webm", ".mov", ".jpg", ".jpeg", ".png", ".webp", ".gif"}
                files = sorted(
                    [p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() in media_exts],
                    key=lambda p: p.name,
                )
                if files:
                    return info, [(p, info) for p in files]
        except Exception as exc:
            if cancel_event.is_set():
                raise PinterestDownloadFailed("Cancelled by user.") from exc
            logger.debug("yt-dlp Pinterest fallback to HTML/image extractor: %s", exc)

    # 2. HTML / Image / Video fallback (handles all Pinterest pictures, GIFs, and video pins)
    if cancel_event.is_set():
        raise PinterestDownloadFailed("Cancelled by user.")
    progress_state["text"] = "Extracting Pinterest image/video..."
    req = urllib.request.Request(resolved_url, headers={"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=PIN_SOCKET_TIMEOUT) as resp:
            page_html = resp.read().decode("utf-8", errors="ignore")
    except Exception as exc:
        raise PinterestDownloadFailed(f"Could not fetch Pinterest page: {exc}") from exc

    title, media_urls = _extract_pinterest_media_from_html(page_html)
    if not media_urls:
        raise PinterestDownloadFailed("Could not find any downloadable image or video on this Pinterest link.")

    items: list[tuple[Path, dict]] = []
    # For single-image pins where we queued both /originals/ and fallback /736x/, stop after first valid photo
    is_video_pin = any(k == "video" for k, _ in media_urls)
    for idx, (kind, m_url) in enumerate(media_urls, start=1):
        if cancel_event.is_set():
            raise PinterestDownloadFailed("Cancelled by user.")
        if is_video_pin and kind != "video":
            continue
        ext = ".mp4" if kind == "video" else (".gif" if m_url.lower().endswith(".gif") else ".jpg")
        dest = output_dir / f"{idx:03d}_pin{ext}"
        try:
            m_req = urllib.request.Request(m_url, headers={"User-Agent": _USER_AGENT, "Referer": "https://www.pinterest.com/"})
            with urllib.request.urlopen(m_req, timeout=PIN_SOCKET_TIMEOUT) as resp, open(dest, "wb") as out_f:
                shutil.copyfileobj(resp, out_f)
            if dest.is_file() and dest.stat().st_size > 0:
                items.append((dest, {"title": title}))
                if not is_video_pin and "/originals/" in m_url:
                    break
        except Exception:
            if dest.exists():
                dest.unlink(missing_ok=True)
            continue

    if not items:
        raise PinterestDownloadFailed("Failed to download the Pinterest media file.")
    return {"title": title}, items


@Client.on_message(filters.command(["pindl", "pin"]) & authorized_filter())
async def pindl_command(client: Client, message: Message):
    actor_id = get_actor_id(message)
    command = getattr(message, "command", None) or []
    args = [str(item).strip() for item in command[1:] if str(item).strip()]
    if not args:
        args = (message.text or "").split()[1:]
    if not args:
        await message.reply_text("Usage: <code>/pindl PINTEREST_URL</code>", parse_mode=ParseMode.HTML)
        return

    try:
        url = validate_pinterest_url(args[0])
    except ValueError as exc:
        await message.reply_text(str(exc), parse_mode=ParseMode.HTML)
        return

    try:
        target_chat, thread_id = await get_destination(message, actor_id, client=client)
    except LookupError as exc:
        await message.reply_text(f"🎯 {exc}")
        return

    if target_chat != message.chat.id and not await ensure_peer(client, target_chat):
        await message.reply_text(
            "❌ The bot cannot access the configured destination. Add it to that group as a regular member, then retry."
        )
        return

    if _DOWNLOAD_LOCK.locked():
        await message.reply_text("⏳ Another Pinterest download is already running. Try again when it finishes.")
        return

    cancel_ev = asyncio.Event()
    _PINDL_CANCEL_EVENTS[actor_id] = cancel_ev
    status_box = StatusBox(
        None,
        message.reply_text,
        owner_key=actor_id,
        markup_fn=lambda: InlineKeyboardMarkup(
            [[InlineKeyboardButton("🛑 Cancel", callback_data=f"pindl_cancel:{actor_id}")]]
        ),
    )
    await status_box.update("📌 Checking Pinterest link and extracting media...", force=True)
    temp_root = Path(tempfile.mkdtemp(prefix="waguri-pindl-", dir="/tmp"))
    progress_state = {"text": "Starting Pinterest download..."}

    try:
        async with _DOWNLOAD_LOCK:
            task = asyncio.create_task(
                asyncio.to_thread(_download_pinterest_sync, url, temp_root, cancel_ev, progress_state)
            )
            last_status = ""
            while not task.done():
                await asyncio.sleep(2.0)
                latest = progress_state.get("text", "")
                if latest and latest != last_status:
                    last_status = latest
                    await status_box.update(f"⏬ {latest}")
            info, items = await task

        title = str(info.get("title") or "Pinterest Pin").strip()
        caption = title[:1024]
        total_bytes = sum(p.stat().st_size for p, _ in items)

        async def on_upload_stage(text: str):
            await status_box.update(text)

        progress = _progress_cb(on_upload_stage, f"⬆️ Uploading {title[:40]}")
        await status_box.update(f"⬆️ Uploading {len(items)} item(s)...", force=True)

        if len(items) == 1:
            fpath, meta = items[0]
            suffix = fpath.suffix.lower()
            common = {
                "chat_id": target_chat,
                "caption": caption,
                "parse_mode": ParseMode.DISABLED,
                "message_thread_id": thread_id,
                "progress": progress,
            }
            if suffix == ".gif":
                await safe_execute(client.send_animation, animation=str(fpath), **common)
            elif suffix in {".jpg", ".jpeg", ".png", ".webp"}:
                await safe_execute(client.send_photo, photo=str(fpath), **common)
            else:
                w = int(meta.get("width") or 0)
                h = int(meta.get("height") or 0)
                dims = {"width": w, "height": h} if (w > 0 and h > 0) else {}
                await safe_execute(
                    client.send_video,
                    video=str(fpath),
                    duration=int(meta.get("duration") or 0),
                    supports_streaming=True,
                    **dims,
                    **common,
                )
        else:
            media_group = []
            for idx, (fpath, meta) in enumerate(items):
                suffix = fpath.suffix.lower()
                item_caption = caption if idx == 0 else ""
                if suffix in {".jpg", ".jpeg", ".png", ".webp"}:
                    media_group.append(InputMediaPhoto(str(fpath), caption=item_caption, parse_mode=ParseMode.DISABLED))
                else:
                    media_group.append(
                        InputMediaVideo(
                            str(fpath),
                            caption=item_caption,
                            parse_mode=ParseMode.DISABLED,
                            duration=int(meta.get("duration") or 0),
                            supports_streaming=True,
                        )
                    )
            for chunk_start in range(0, len(media_group), 10):
                chunk = media_group[chunk_start : chunk_start + 10]
                await safe_execute(
                    client.send_media_group,
                    chat_id=target_chat,
                    media=chunk,
                    message_thread_id=thread_id,
                )

        status_box.markup_fn = None
        await status_box.update(
            f"✅ Pinterest media uploaded ({len(items)} item(s), {total_bytes / (1024*1024):.2f} MB).",
            force=True,
        )
    except PinterestDownloadFailed as exc:
        status_box.markup_fn = None
        await status_box.update(f"❌ Pinterest download failed.\n{str(exc)[:700]}", force=True)
    except Exception as exc:  # noqa: BLE001
        status_box.markup_fn = None
        logger.exception("/pindl command failed")
        await status_box.update(f"❌ Pinterest download/upload failed: {str(exc)[:700]}", force=True)
    finally:
        _PINDL_CANCEL_EVENTS.pop(actor_id, None)
        shutil.rmtree(temp_root, ignore_errors=True)


@Client.on_callback_query(authorized_filter() & filters.regex(r"^pindl_cancel:"))
async def pindl_cancel_callback(client: Client, query: CallbackQuery):
    target_uid = int(query.data.split(":", 1)[1])
    if get_actor_id(query) != target_uid:
        await query.answer("Only the requester can cancel.", show_alert=True)
        return
    ev = _PINDL_CANCEL_EVENTS.get(target_uid)
    if ev:
        ev.set()
        await query.answer("Cancellation requested.")
    else:
        await query.answer("Download already finished.")


@Client.on_message(filters.command("pinstatus") & authorized_filter())
async def pin_status_command(client: Client, message: Message):
    text = (
        "📌 <b>Pinterest Downloader Status</b>\n\n"
        f"• <b>yt-dlp (video pins):</b> {'Ready' if yt_dlp is not None else 'Missing (image/HTML fallback active)'}\n"
        "• <b>Image &amp; pin.it redirect extractor:</b> Ready\n\n"
        "Usage: <code>/pindl https://www.pinterest.com/pin/...</code> or <code>/pin https://pin.it/...</code>"
    )
    await message.reply_text(text, parse_mode=ParseMode.HTML)

"""Reddit Video, Photo, GIF & Gallery saver for Waguri.

Commands (authorized users / owner):
    /redditdl <Reddit URL>
    /reddit <Reddit URL>
    /rdl <Reddit URL>
    /redditstatus
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import shutil
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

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

REDDIT_SOCKET_TIMEOUT = max(10, int(os.environ.get("REDDIT_SOCKET_TIMEOUT", "25") or 25))
_DOWNLOAD_LOCK = asyncio.Lock()
_REDDIT_CANCEL_EVENTS: dict[int, asyncio.Event] = {}

_USER_AGENT = "python:waguri-save-bot:v2.0 (by /u/NotSoErudite)"


class RedditDownloadFailed(RuntimeError):
    """Raised when a Reddit download fails."""


def validate_reddit_url(value: str) -> str:
    candidate = (value or "").strip().strip("<>[](){}.,;\"'")
    if not candidate:
        raise ValueError("Send a Reddit URL after the command (e.g. <code>/redditdl https://www.reddit.com/r/...</code>).")
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise ValueError("That URL is not valid.") from exc
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = (
        host == "reddit.com"
        or host.endswith(".reddit.com")
        or host == "redd.it"
        or host == "v.redd.it"
        or host == "i.redd.it"
    )
    if parsed.scheme not in {"http", "https"} or not allowed or not parsed.path or parsed.path == "/":
        raise ValueError("Only Reddit post, video, photo, gallery, and redd.it links are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing login credentials are not accepted.")
    return candidate


def _resolve_reddit_url(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=REDDIT_SOCKET_TIMEOUT) as resp:
        return resp.geturl()


def _to_json_endpoint(url: str) -> str:
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if not path.endswith(".json"):
        path = f"{path}.json"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def extract_reddit_media_from_json(payload: object) -> tuple[str, list[tuple[str, str]]]:
    """Extract (title, [(kind, url), ...]) from Reddit's post .json response."""
    post_data = None
    if isinstance(payload, list) and payload:
        first = payload[0]
        if isinstance(first, dict):
            children = first.get("data", {}).get("children", [])
            if children and isinstance(children[0], dict):
                post_data = children[0].get("data")
    elif isinstance(payload, dict):
        children = payload.get("data", {}).get("children", [])
        if children and isinstance(children[0], dict):
            post_data = children[0].get("data")

    if not isinstance(post_data, dict):
        return "Reddit Post", []

    # Follow crosspost parent if current post wraps another post
    if not post_data.get("is_gallery") and not post_data.get("secure_media") and post_data.get("crosspost_parent_list"):
        parent = post_data["crosspost_parent_list"][0]
        if isinstance(parent, dict):
            post_data = parent

    title = str(post_data.get("title") or "Reddit Post").strip()
    media: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(kind: str, raw_url: str) -> None:
        clean = html.unescape(str(raw_url or "")).strip()
        if clean.startswith("http") and clean not in seen:
            seen.add(clean)
            media.append((kind, clean))

    # 1. Gallery posts (multiple images / GIFs in exact order)
    if post_data.get("is_gallery") and isinstance(post_data.get("media_metadata"), dict):
        meta_map = post_data["media_metadata"]
        order = [
            item.get("media_id")
            for item in (post_data.get("gallery_data") or {}).get("items", [])
            if isinstance(item, dict) and item.get("media_id")
        ]
        for mid in (order or list(meta_map.keys())):
            item = meta_map.get(mid)
            if not isinstance(item, dict) or item.get("status") != "valid":
                continue
            src = item.get("s") or {}
            if src.get("mp4"):
                _add("video", src["mp4"])
            elif src.get("gif"):
                _add("gif", src["gif"])
            elif src.get("u"):
                _add("photo", src["u"])
        if media:
            return title, media

    # 2. Reddit-hosted video
    reddit_video = (
        (post_data.get("secure_media") or {}).get("reddit_video")
        or (post_data.get("media") or {}).get("reddit_video")
    )
    if isinstance(reddit_video, dict) and reddit_video.get("fallback_url"):
        kind = "gif" if reddit_video.get("is_gif") else "video"
        _add(kind, reddit_video["fallback_url"])
        return title, media

    # 3. Direct image / GIF URL (i.redd.it, imgur, etc.)
    dest_url = str(post_data.get("url_overridden_by_dest") or post_data.get("url") or "")
    low = dest_url.lower().split("?", 1)[0]
    if low.endswith(".gif"):
        _add("gif", dest_url)
    elif low.endswith((".jpg", ".jpeg", ".png", ".webp")):
        _add("photo", dest_url)
    elif low.endswith(".mp4"):
        _add("video", dest_url)

    # 4. Preview images fallback
    if not media:
        images = (post_data.get("preview") or {}).get("images") or []
        if images and isinstance(images[0], dict):
            mp4_url = (((images[0].get("variants") or {}).get("mp4") or {}).get("source") or {}).get("url")
            gif_url = (((images[0].get("variants") or {}).get("gif") or {}).get("source") or {}).get("url")
            src_url = (images[0].get("source") or {}).get("url")
            if mp4_url:
                _add("video", mp4_url)
            elif gif_url:
                _add("gif", gif_url)
            elif src_url:
                _add("photo", src_url)

    return title, media


def _download_reddit_sync(
    url: str,
    output_dir: Path,
    cancel_event: asyncio.Event,
    progress_state: dict[str, str],
) -> tuple[dict, list[tuple[Path, dict]]]:
    resolved_url = url
    parsed = urlsplit(url)
    if (parsed.hostname or "").lower() == "redd.it" or "/s/" in parsed.path:
        try:
            resolved_url = _resolve_reddit_url(url)
        except Exception:
            resolved_url = url

    # 1. Try yt-dlp first for Reddit videos (merges v.redd.it video + audio automatically)
    if yt_dlp is not None:
        def _hook(d: dict) -> None:
            if cancel_event.is_set():
                raise yt_dlp.utils.DownloadError("Cancelled by user.")
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                if total > 0:
                    progress_state["text"] = f"Downloading Reddit video: {downloaded / total * 100:.1f}%"
                else:
                    progress_state["text"] = f"Downloading Reddit video: {downloaded / (1024*1024):.1f} MB"

        opts = {
            "outtmpl": str(output_dir / "%(autonumber)03d_%(id)s.%(ext)s"),
            "format": "bv*+ba/b/best",
            "merge_output_format": "mp4",
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": REDDIT_SOCKET_TIMEOUT,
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
                raise RedditDownloadFailed("Cancelled by user.") from exc
            logger.debug("yt-dlp Reddit fallback to JSON extractor: %s", exc)

    # 2. Reddit post .json extractor (handles all photos, GIFs, galleries, and fallback video)
    if cancel_event.is_set():
        raise RedditDownloadFailed("Cancelled by user.")
    progress_state["text"] = "Fetching Reddit post media..."

    json_url = _to_json_endpoint(resolved_url)
    req = urllib.request.Request(json_url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=REDDIT_SOCKET_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception as exc:
        raise RedditDownloadFailed(f"Could not fetch Reddit post metadata: {exc}") from exc

    title, media_urls = extract_reddit_media_from_json(payload)
    if not media_urls:
        raise RedditDownloadFailed("No downloadable photo, GIF, or video was found in this Reddit post.")

    items: list[tuple[Path, dict]] = []
    for idx, (kind, m_url) in enumerate(media_urls, start=1):
        if cancel_event.is_set():
            raise RedditDownloadFailed("Cancelled by user.")
        ext = ".mp4" if kind == "video" else (".gif" if kind == "gif" else ".jpg")
        dest = output_dir / f"{idx:03d}_reddit{ext}"
        m_req = urllib.request.Request(m_url, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(m_req, timeout=REDDIT_SOCKET_TIMEOUT) as resp, open(dest, "wb") as out_f:
            shutil.copyfileobj(resp, out_f)
        if dest.is_file() and dest.stat().st_size > 0:
            items.append((dest, {"title": title}))

    if not items:
        raise RedditDownloadFailed("Failed to download Reddit media files.")
    return {"title": title}, items


@Client.on_message(filters.command(["redditdl", "reddit", "rdl"]) & authorized_filter())
async def redditdl_command(client: Client, message: Message):
    actor_id = get_actor_id(message)
    command = getattr(message, "command", None) or []
    args = [str(item).strip() for item in command[1:] if str(item).strip()]
    if not args:
        args = (message.text or "").split()[1:]
    if not args:
        await message.reply_text("Usage: <code>/redditdl REDDIT_URL</code>", parse_mode=ParseMode.HTML)
        return

    try:
        url = validate_reddit_url(args[0])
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
        await message.reply_text("⏳ Another Reddit download is already running. Try again when it finishes.")
        return

    cancel_ev = asyncio.Event()
    _REDDIT_CANCEL_EVENTS[actor_id] = cancel_ev
    status_box = StatusBox(
        None,
        message.reply_text,
        owner_key=actor_id,
        markup_fn=lambda: InlineKeyboardMarkup(
            [[InlineKeyboardButton("🛑 Cancel", callback_data=f"redditdl_cancel:{actor_id}")]]
        ),
    )
    await status_box.update("👽 Checking Reddit link and extracting media...", force=True)
    temp_root = Path(tempfile.mkdtemp(prefix="waguri-redditdl-", dir="/tmp"))
    progress_state = {"text": "Starting Reddit download..."}

    try:
        async with _DOWNLOAD_LOCK:
            task = asyncio.create_task(
                asyncio.to_thread(_download_reddit_sync, url, temp_root, cancel_ev, progress_state)
            )
            last_status = ""
            while not task.done():
                await asyncio.sleep(2.0)
                latest = progress_state.get("text", "")
                if latest and latest != last_status:
                    last_status = latest
                    await status_box.update(f"⏬ {latest}")
            info, items = await task

        title = str(info.get("title") or "Reddit Post").strip()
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
            f"✅ Reddit media uploaded ({len(items)} item(s), {total_bytes / (1024*1024):.2f} MB).",
            force=True,
        )
    except RedditDownloadFailed as exc:
        status_box.markup_fn = None
        await status_box.update(f"❌ Reddit download failed.\n{str(exc)[:700]}", force=True)
    except Exception as exc:  # noqa: BLE001
        status_box.markup_fn = None
        logger.exception("/redditdl command failed")
        await status_box.update(f"❌ Reddit download/upload failed: {str(exc)[:700]}", force=True)
    finally:
        _REDDIT_CANCEL_EVENTS.pop(actor_id, None)
        shutil.rmtree(temp_root, ignore_errors=True)


@Client.on_callback_query(authorized_filter() & filters.regex(r"^redditdl_cancel:"))
async def redditdl_cancel_callback(client: Client, query: CallbackQuery):
    target_uid = int(query.data.split(":", 1)[1])
    if get_actor_id(query) != target_uid:
        await query.answer("Only the requester can cancel.", show_alert=True)
        return
    ev = _REDDIT_CANCEL_EVENTS.get(target_uid)
    if ev:
        ev.set()
        await query.answer("Cancellation requested.")
    else:
        await query.answer("Download already finished.")


@Client.on_message(filters.command("redditstatus") & authorized_filter())
async def reddit_status_command(client: Client, message: Message):
    text = (
        "👽 <b>Reddit Downloader Status</b>\n\n"
        f"• <b>yt-dlp (video+audio merge):</b> {'Ready' if yt_dlp is not None else 'Missing (JSON fallback active)'}\n"
        "• <b>Photo, GIF &amp; Gallery extractor:</b> Ready\n\n"
        "Usage: <code>/redditdl https://www.reddit.com/r/...</code>"
    )
    await message.reply_text(text, parse_mode=ParseMode.HTML)

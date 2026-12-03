"""Instagram Video, Reel, Post (Photo & Carousel) & Story downloader for Waguri.

Commands (authorized users / owner):
    /igdl <Instagram URL> [best|1080p|720p|480p|audio]
    /ig <Instagram URL> [quality]
    /reel <Instagram URL> [quality]
    /igstatus
    /setigcookies   (owner only, reply to a Netscape cookies.txt document)
    /clearigcookies (owner only)
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import html
import http.cookiejar
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image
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

from config import OWNER_ID
from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb, _thumb_param_name

try:
    import yt_dlp
except Exception:  # Keep the bot importable and explain a missing dependency in the command.
    yt_dlp = None

logger = logging.getLogger(__name__)

DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
IG_COOKIE_PATH = Path(os.environ.get("IG_COOKIES_FILE", str(DATA_DIR / "instagram_cookies.txt")))
MAX_IG_FILE_MB = max(0, int(os.environ.get("IG_MAX_FILE_MB", "0") or 0))
IG_SOCKET_TIMEOUT = max(10, int(os.environ.get("IG_SOCKET_TIMEOUT", "25") or 25))

_DOWNLOAD_LOCK = asyncio.Lock()
_COOKIE_LOCK = threading.Lock()
_IGDL_CANCEL_EVENTS: dict[int, asyncio.Event] = {}
# token -> (actor_id, url, created_at)
_IGDL_PENDING_URLS: dict[str, tuple[int, str, float]] = {}
_PENDING_TTL_SECONDS = 900.0
_PENDING_MAX_ITEMS = 200

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class InstagramDownloadFailed(RuntimeError):
    """Raised when an Instagram download fails across all strategies."""


def _prune_pending_urls() -> None:
    now = time.time()
    expired = [k for k, (_, _, ts) in _IGDL_PENDING_URLS.items() if now - ts > _PENDING_TTL_SECONDS]
    for k in expired:
        _IGDL_PENDING_URLS.pop(k, None)
    if len(_IGDL_PENDING_URLS) > _PENDING_MAX_ITEMS:
        oldest = sorted(_IGDL_PENDING_URLS.items(), key=lambda kv: kv[1][2])
        for k, _ in oldest[: len(_IGDL_PENDING_URLS) - _PENDING_MAX_ITEMS]:
            _IGDL_PENDING_URLS.pop(k, None)


def _is_netscape_cookie_text(raw: bytes) -> bool:
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    has_header = any("netscape http cookie file" in ln.lower() for ln in lines[:5])
    has_cookie_row = any(not ln.startswith("#") and ln.count("\t") >= 6 for ln in lines)
    return has_header or has_cookie_row


def _atomic_cookie_write(raw: bytes) -> None:
    IG_COOKIE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _COOKIE_LOCK:
        fd, tmp_name = tempfile.mkstemp(prefix=".ig_cookies_", dir=str(IG_COOKIE_PATH.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, IG_COOKIE_PATH)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass


def _resolve_ig_cookies_file() -> Path | None:
    env_b64 = os.environ.get("IG_COOKIES_B64", "").strip()
    if env_b64:
        try:
            raw = base64.b64decode(env_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("IG_COOKIES_B64 is not valid base64.") from exc
        if not _is_netscape_cookie_text(raw):
            raise ValueError("IG_COOKIES_B64 does not contain a valid Netscape cookies.txt file.")
        digest = hashlib.sha256(raw).hexdigest()
        current_digest = None
        if IG_COOKIE_PATH.is_file():
            try:
                current_digest = hashlib.sha256(IG_COOKIE_PATH.read_bytes()).hexdigest()
            except OSError:
                pass
        if current_digest != digest:
            _atomic_cookie_write(raw)
        return IG_COOKIE_PATH

    if IG_COOKIE_PATH.is_file():
        try:
            raw = IG_COOKIE_PATH.read_bytes()
        except OSError:
            return None
        if not raw:
            return None
        if not _is_netscape_cookie_text(raw):
            raise ValueError("Saved Instagram cookie file is not a valid Netscape cookies.txt export.")
        return IG_COOKIE_PATH
    return None


def validate_instagram_url(value: str) -> str:
    candidate = (value or "").strip().strip("<>[](){}.,;\"'")
    if not candidate:
        raise ValueError("Send an Instagram URL after the command.")
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise ValueError("That URL is not valid.") from exc
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = (
        host == "instagram.com"
        or host.endswith(".instagram.com")
        or host == "instagr.am"
        or host.endswith(".instagr.am")
    )
    if parsed.scheme not in {"http", "https"} or not allowed or not parsed.path or parsed.path == "/":
        raise ValueError("Only Instagram Reel, Post, TV, and Story links are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing login credentials are not accepted.")
    return candidate


def _parse_ig_args(message: Message) -> tuple[str, str]:
    command = getattr(message, "command", None) or []
    args = [str(item).strip() for item in command[1:] if str(item).strip()]
    if not args:
        args = (message.text or "").split()[1:]
    if not args:
        raise ValueError(
            "Usage: <code>/igdl URL [best|1080p|720p|480p|audio]</code>"
        )
    url = validate_instagram_url(args[0])
    quality = args[1].lower() if len(args) > 1 else ""
    allowed = {"", "best", "1080p", "720p", "480p", "audio"}
    if quality not in allowed:
        raise ValueError("Quality must be best, 1080p, 720p, 480p or audio.")
    return url, quality


def _format_selector(quality: str) -> str:
    if quality == "audio":
        return "bestaudio/best"
    if quality == "best" or not quality:
        return "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/best"
    height = int(quality[:-1])
    return f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/b[height<={height}][ext=mp4]/bv*[height<={height}]+ba/best"


def _prepare_ig_thumbnail(media_path: Path, attempt_dir: Path, idx: int = 0) -> str | None:
    candidates = [
        p for p in attempt_dir.iterdir()
        if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"} and p != media_path
    ]
    if not candidates:
        return None
    stem_match = [p for p in candidates if p.stem == media_path.stem]
    src_thumb = stem_match[0] if stem_match else max(candidates, key=lambda x: x.stat().st_mtime)
    out_path = attempt_dir / f"ig_thumb_{idx}.jpg"
    try:
        with Image.open(src_thumb) as img:
            img = img.convert("RGB")
            img.thumbnail((320, 320), Image.Resampling.LANCZOS)
            quality = 85
            img.save(out_path, format="JPEG", quality=quality, optimize=True)
            while out_path.stat().st_size > 200 * 1024 and quality > 45:
                quality -= 8
                img.save(out_path, format="JPEG", quality=quality, optimize=True)
        return str(out_path) if out_path.stat().st_size <= 200 * 1024 else None
    except Exception:
        return None


def _collect_downloaded_items(info: dict, output_dir: Path) -> list[tuple[Path, dict]]:
    """Collect downloaded file paths paired with their metadata dict."""
    items: list[tuple[Path, dict]] = []
    entries = info.get("entries")
    if isinstance(entries, list) and entries:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            path_str = entry.get("_filename") or (entry.get("requested_downloads") or [{}])[0].get("filepath")
            if path_str and Path(path_str).is_file():
                items.append((Path(path_str), entry))
    else:
        req = (info.get("requested_downloads") or [{}])[0]
        path_str = req.get("filepath") or info.get("_filename")
        if path_str and Path(path_str).is_file():
            items.append((Path(path_str), info))

    if not items:
        media_exts = {".mp4", ".mkv", ".webm", ".mov", ".m4a", ".mp3", ".opus", ".jpg", ".jpeg", ".png", ".webp"}
        files = sorted(
            [p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() in media_exts and not p.name.startswith("ig_thumb_")],
            key=lambda p: p.name,
        )
        for p in files:
            items.append((p, info))
    return items


def _build_opener(cookie_file: Path | None) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = []
    if cookie_file and cookie_file.is_file():
        cj = http.cookiejar.MozillaCookieJar(str(cookie_file))
        try:
            cj.load(ignore_discard=True, ignore_expires=True)
            handlers.append(urllib.request.HTTPCookieProcessor(cj))
        except Exception:
            logger.debug("Could not load IG cookies into urllib opener", exc_info=True)
    return urllib.request.build_opener(*handlers)


def _extract_shortcode(url: str) -> str | None:
    m = re.search(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else None


def _extract_post_media_from_html(page_html: str) -> tuple[str, list[tuple[str, str]]]:
    """Extract (caption, [(media_type, media_url), ...]) from Instagram embed/post HTML."""
    title = "Instagram Post"
    media: list[tuple[str, str]] = []
    seen_urls: set[str] = set()

    def _add(kind: str, u: str) -> None:
        clean = html.unescape(u).replace("\\u0026", "&").replace("\\/", "/").strip()
        if clean.startswith("http") and clean not in seen_urls:
            seen_urls.add(clean)
            media.append((kind, clean))

    # 1. Try embedded JSON payload (window.__additionalDataLoaded / gql / shortcode_media)
    for m in re.finditer(r'"video_url"\s*:\s*"([^"]+)"', page_html):
        _add("video", m.group(1))
    for m in re.finditer(r'"display_url"\s*:\s*"([^"]+)"', page_html):
        # Skip display_url if a video_url was already extracted for a single reel/video
        _add("photo", m.group(1))

    # 2. Fallback to OpenGraph meta tags
    if not media:
        for m in re.finditer(
            r'<meta[^>]+property=["\']og:(video(?::secure_url)?|image)["\'][^>]+content=["\']([^"\']+)["\']',
            page_html,
            re.IGNORECASE,
        ):
            kind = "video" if m.group(1).lower().startswith("video") else "photo"
            _add(kind, m.group(2))

    # 3. Caption / title from og:description or <title>
    desc_m = re.search(
        r'<meta[^>]+property=["\']og:(?:description|title)["\'][^>]+content=["\']([^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    )
    if desc_m:
        title = html.unescape(desc_m.group(1)).strip()

    # If both video and its poster display_url were matched on a single non-carousel post, prefer video
    videos = [x for x in media if x[0] == "video"]
    photos = [x for x in media if x[0] == "photo"]
    if videos and len(videos) == 1 and len(photos) == 1:
        media = videos

    return title, media


def _download_ig_post_fallback_sync(
    url: str,
    output_dir: Path,
    cookie_file: Path | None,
    cancel_event: asyncio.Event,
) -> tuple[dict, list[tuple[Path, dict]]]:
    """Fallback for Instagram photo posts & mixed carousels when yt-dlp finds no video."""
    opener = _build_opener(cookie_file)
    shortcode = _extract_shortcode(url)
    candidate_pages = []
    if shortcode:
        candidate_pages.append(f"https://www.instagram.com/p/{shortcode}/embed/captioned/")
        candidate_pages.append(f"https://www.instagram.com/p/{shortcode}/")
    candidate_pages.append(url)

    title = "Instagram Post"
    media_urls: list[tuple[str, str]] = []
    for page_url in candidate_pages:
        if cancel_event.is_set():
            raise InstagramDownloadFailed("Cancelled by user.")
        try:
            req = urllib.request.Request(page_url, headers={"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"})
            with opener.open(req, timeout=IG_SOCKET_TIMEOUT) as resp:
                raw_html = resp.read().decode("utf-8", errors="ignore")
            title, media_urls = _extract_post_media_from_html(raw_html)
            if media_urls:
                break
        except Exception:
            logger.debug("IG post fallback page fetch failed for %s", page_url, exc_info=True)

    if not media_urls:
        raise InstagramDownloadFailed(
            "Could not extract media from this Instagram post. "
            "If it is private or login-walled, upload fresh cookies with /setigcookies."
        )

    items: list[tuple[Path, dict]] = []
    for idx, (kind, m_url) in enumerate(media_urls, start=1):
        if cancel_event.is_set():
            raise InstagramDownloadFailed("Cancelled by user.")
        ext = ".mp4" if kind == "video" else ".jpg"
        dest = output_dir / f"{idx:03d}_ig_post{ext}"
        req = urllib.request.Request(m_url, headers={"User-Agent": _USER_AGENT, "Referer": "https://www.instagram.com/"})
        with opener.open(req, timeout=IG_SOCKET_TIMEOUT) as resp, open(dest, "wb") as out_f:
            shutil.copyfileobj(resp, out_f)
        if dest.is_file() and dest.stat().st_size > 0:
            items.append((dest, {"title": title}))

    if not items:
        raise InstagramDownloadFailed("Failed to download media files from this Instagram post.")
    return {"title": title}, items


def _friendly_ig_error(exc: Exception) -> str:
    msg = str(exc)
    low = msg.lower()
    if "login required" in low or "rate-limit" in low or "checkpoint" in low or "cookies" in low:
        return (
            "Instagram requires login or rate-limited this request. "
            "Upload fresh Instagram cookies with /setigcookies (or set IG_COOKIES_B64)."
        )
    if "private" in low or "not available" in low:
        return "This Instagram post/story is private or unavailable."
    return msg[:600]


def _download_ig_sync(
    url: str,
    quality: str,
    output_dir: Path,
    cookie_file: Path | None,
    cancel_event: asyncio.Event,
    progress_state: dict[str, str],
) -> tuple[dict, list[tuple[Path, dict]]]:
    if yt_dlp is None:
        return _download_ig_post_fallback_sync(url, output_dir, cookie_file, cancel_event)

    def _hook(d: dict) -> None:
        if cancel_event.is_set():
            raise yt_dlp.utils.DownloadError("Cancelled by user.")
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes") or 0
            if total > 0:
                pct = downloaded / total * 100
                progress_state["text"] = (
                    f"Downloading Instagram media: {pct:.1f}% "
                    f"({downloaded / (1024*1024):.1f} / {total / (1024*1024):.1f} MB)"
                )
            else:
                progress_state["text"] = f"Downloading Instagram media: {downloaded / (1024*1024):.1f} MB"

    opts: dict = {
        "outtmpl": str(output_dir / "%(autonumber)03d_%(id)s.%(ext)s"),
        "format": _format_selector(quality),
        "merge_output_format": "mp4",
        "writethumbnail": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": IG_SOCKET_TIMEOUT,
        "retries": 3,
        "fragment_retries": 3,
        "progress_hooks": [_hook],
        "http_headers": {"User-Agent": _USER_AGENT},
    }
    if quality == "audio":
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "m4a", "preferredquality": "192"}
        ]
    if cookie_file and cookie_file.is_file():
        opts["cookiefile"] = str(cookie_file)

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except Exception as exc:
        low = str(exc).lower()
        # Photo posts / photo carousels have no video stream -> fall back to post extractor
        if any(tok in low for tok in ("no video", "no suitable format", "empty media", "unsupported url")) or "/p/" in url:
            try:
                return _download_ig_post_fallback_sync(url, output_dir, cookie_file, cancel_event)
            except Exception as fb_exc:
                raise InstagramDownloadFailed(_friendly_ig_error(fb_exc)) from fb_exc
        raise InstagramDownloadFailed(_friendly_ig_error(exc)) from exc

    if not isinstance(info, dict):
        return _download_ig_post_fallback_sync(url, output_dir, cookie_file, cancel_event)
    items = _collect_downloaded_items(info, output_dir)
    if not items:
        return _download_ig_post_fallback_sync(url, output_dir, cookie_file, cancel_event)
    return info, items


async def _run_igdl_job(
    client: Client,
    message: Message,
    actor_id: int,
    url: str,
    quality: str,
) -> None:
    try:
        target_chat, thread_id = await get_destination(message, actor_id, client=client)
    except LookupError as exc:
        await message.reply_text(f"🎯 {exc}")
        return

    if not await ensure_peer(client, target_chat):
        await message.reply_text(
            "❌ The bot cannot access the configured destination. Add it to that group as a regular member, then retry."
        )
        return

    if _DOWNLOAD_LOCK.locked():
        await message.reply_text("⏳ Another Instagram download is already running. Try again when it finishes.")
        return

    cancel_ev = asyncio.Event()
    _IGDL_CANCEL_EVENTS[actor_id] = cancel_ev
    status_box = StatusBox(
        None,
        message.reply_text,
        owner_key=actor_id,
        markup_fn=lambda: InlineKeyboardMarkup(
            [[InlineKeyboardButton("🛑 Cancel", callback_data=f"igdl_cancel:{actor_id}")]]
        ),
    )
    await status_box.update("🔎 Checking the Instagram link and extracting media...", force=True)
    temp_root = Path(tempfile.mkdtemp(prefix="waguri-igdl-", dir="/tmp"))
    progress_state = {"text": "Starting Instagram download..."}

    try:
        cookie_file = _resolve_ig_cookies_file()
        async with _DOWNLOAD_LOCK:
            download_task = asyncio.create_task(
                asyncio.to_thread(_download_ig_sync, url, quality, temp_root, cookie_file, cancel_ev, progress_state)
            )
            last_status = ""
            while not download_task.done():
                await asyncio.sleep(2.5)
                latest = progress_state.get("text", "")
                if latest and latest != last_status:
                    last_status = latest
                    await status_box.update(f"⏬ {latest}")
            info, items = await download_task

        total_bytes = sum(p.stat().st_size for p, _ in items)
        if MAX_IG_FILE_MB and total_bytes > MAX_IG_FILE_MB * 1024 * 1024:
            raise InstagramDownloadFailed(
                f"Downloaded media ({total_bytes / (1024*1024):.1f} MB) exceeds IG_MAX_FILE_MB={MAX_IG_FILE_MB} MB."
            )

        title = str(info.get("title") or info.get("description") or "Instagram Media").strip()
        caption = title[:1024]

        async def on_upload_stage(text: str):
            await status_box.update(text)

        progress = _progress_cb(on_upload_stage, f"⬆️ Uploading {title[:40]}")
        await status_box.update(f"⬆️ Uploading {len(items)} item(s)...", force=True)

        if len(items) == 1:
            fpath, meta = items[0]
            suffix = fpath.suffix.lower()
            thumb_path = _prepare_ig_thumbnail(fpath, temp_root, 0)
            common = {
                "chat_id": target_chat,
                "caption": caption,
                "parse_mode": ParseMode.DISABLED,
                "message_thread_id": thread_id,
                "progress": progress,
            }
            if quality == "audio" or suffix in {".m4a", ".mp3", ".opus"}:
                t_key = _thumb_param_name(client.send_audio)
                if thumb_path and t_key:
                    common[t_key] = thumb_path
                await safe_execute(client.send_audio, audio=str(fpath), duration=int(meta.get("duration") or 0), **common)
            elif suffix in {".jpg", ".jpeg", ".png", ".webp"}:
                await safe_execute(client.send_photo, photo=str(fpath), **common)
            else:
                t_key = _thumb_param_name(client.send_video)
                if thumb_path and t_key:
                    common[t_key] = thumb_path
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
            f"✅ Instagram media uploaded ({len(items)} item(s), {total_bytes / (1024*1024):.1f} MB).",
            force=True,
        )
    except InstagramDownloadFailed as exc:
        status_box.markup_fn = None
        await status_box.update(f"❌ Instagram download failed.\n{str(exc)[:700]}", force=True)
    except Exception as exc:  # noqa: BLE001
        status_box.markup_fn = None
        logger.exception("/igdl command failed")
        await status_box.update(f"❌ Instagram download/upload failed: {str(exc)[:700]}", force=True)
    finally:
        _IGDL_CANCEL_EVENTS.pop(actor_id, None)
        shutil.rmtree(temp_root, ignore_errors=True)


@Client.on_message(filters.command(["igdl", "ig", "reel"]) & authorized_filter())
async def igdl_command(client: Client, message: Message):
    actor_id = get_actor_id(message)
    try:
        url, quality = _parse_ig_args(message)
    except ValueError as exc:
        await message.reply_text(str(exc), parse_mode=ParseMode.HTML)
        return

    if quality:
        await _run_igdl_job(client, message, actor_id, url, quality)
        return

    _prune_pending_urls()
    token = hashlib.sha256(f"{actor_id}:{url}:{time.time()}".encode()).hexdigest()[:12]
    _IGDL_PENDING_URLS[token] = (actor_id, url, time.time())
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎬 Best Quality", callback_data=f"igdl_pick:{token}:best"),
                InlineKeyboardButton("📺 1080p", callback_data=f"igdl_pick:{token}:1080p"),
            ],
            [
                InlineKeyboardButton("📱 720p", callback_data=f"igdl_pick:{token}:720p"),
                InlineKeyboardButton("🎵 Audio Only", callback_data=f"igdl_pick:{token}:audio"),
            ],
            [InlineKeyboardButton("🛑 Cancel", callback_data=f"igdl_pick:{token}:cancel")],
        ]
    )
    await message.reply_text(
        f"📸 <b>Choose Instagram format:</b>",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


@Client.on_callback_query(authorized_filter() & filters.regex(r"^igdl_pick:"))
async def igdl_picker_callback(client: Client, query: CallbackQuery):
    _, token, quality = query.data.split(":", 2)
    entry = _IGDL_PENDING_URLS.pop(token, None)
    if not entry:
        await query.answer("This picker expired. Run /igdl again.", show_alert=True)
        return
    owner_id, url, _ = entry
    if get_actor_id(query) != owner_id:
        await query.answer("Only the requester can choose quality.", show_alert=True)
        return
    await query.answer()
    if quality == "cancel":
        await query.message.edit_text("🛑 Instagram download cancelled.")
        return
    await query.message.delete()
    await _run_igdl_job(client, query.message, owner_id, url, quality)


@Client.on_callback_query(authorized_filter() & filters.regex(r"^igdl_cancel:"))
async def igdl_cancel_callback(client: Client, query: CallbackQuery):
    target_uid = int(query.data.split(":", 1)[1])
    if get_actor_id(query) != target_uid:
        await query.answer("Only the requester can cancel.", show_alert=True)
        return
    ev = _IGDL_CANCEL_EVENTS.get(target_uid)
    if ev:
        ev.set()
        await query.answer("Cancellation requested.")
    else:
        await query.answer("Download already finished.")


@Client.on_message(filters.command("igstatus") & authorized_filter())
async def ig_status_command(client: Client, message: Message):
    ytdlp_ok = yt_dlp is not None
    cookie_status = "Not configured (public posts/reels may work; login-walled/stories need cookies)"
    try:
        cookie_file = _resolve_ig_cookies_file()
        if cookie_file:
            cookie_status = f"Ready ({cookie_file.name})"
    except ValueError as exc:
        cookie_status = f"Invalid ({exc})"

    text = (
        "📸 <b>Instagram Downloader Status</b>\n\n"
        f"• <b>yt-dlp:</b> {'Ready' if ytdlp_ok else 'Missing'}\n"
        f"• <b>Post photo/carousel fallback:</b> Ready\n"
        f"• <b>Cookies:</b> {html.escape(cookie_status)}\n"
        f"• <b>Max file size:</b> {f'{MAX_IG_FILE_MB} MB' if MAX_IG_FILE_MB else 'Telegram limit'}\n\n"
        "Usage: <code>/igdl https://www.instagram.com/reel/...</code> or <code>/igdl https://www.instagram.com/p/...</code>"
    )
    await message.reply_text(text, parse_mode=ParseMode.HTML)


@Client.on_message(filters.command("setigcookies") & filters.user(OWNER_ID))
async def set_ig_cookies_command(client: Client, message: Message):
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if int(chat_id or 0) != int(OWNER_ID):
        await message.reply_text("For security, send Instagram cookies.txt directly to this bot in a private chat.")
        return

    source = getattr(message, "reply_to_message", None)
    document = getattr(source, "document", None) if source else None
    if not document:
        await message.reply_text(
            "Reply to a Netscape <code>cookies.txt</code> document with <code>/setigcookies</code>.\n"
            "For persistence across redeploys, set <code>IG_COOKIES_B64</code> in your environment.",
            parse_mode=ParseMode.HTML,
        )
        return
    if int(getattr(document, "file_size", 0) or 0) > 2 * 1024 * 1024:
        await message.reply_text("❌ Cookie files larger than 2 MB are rejected.")
        return

    status = await message.reply_text("⏳ Validating and saving Instagram cookies...")
    temp_dir = None
    try:
        temp_dir = Path(tempfile.mkdtemp(prefix="waguri-ig-cookies-", dir="/tmp"))
        downloaded = await client.download_media(source, file_name=str(temp_dir / "incoming_cookies.txt"))
        if not downloaded or not Path(downloaded).is_file():
            raise RuntimeError("Telegram did not return the cookie file.")
        raw = Path(downloaded).read_bytes()
        if not _is_netscape_cookie_text(raw):
            raise ValueError("Invalid format. Export cookies as Netscape cookies.txt.")
        _atomic_cookie_write(raw)
        os.environ.pop("IG_COOKIES_B64", None)
        await status.edit_text("✅ Instagram cookies saved locally (mode 600).")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Could not save Instagram cookies")
        await status.edit_text(f"❌ Could not save cookies: {str(exc)[:700]}")
    finally:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("clearigcookies") & filters.user(OWNER_ID))
async def clear_ig_cookies_command(client: Client, message: Message):
    os.environ.pop("IG_COOKIES_B64", None)
    removed = False
    try:
        if IG_COOKIE_PATH.is_file():
            IG_COOKIE_PATH.unlink()
            removed = True
    except OSError:
        logger.exception("Could not remove Instagram cookie file")
        await message.reply_text("❌ Could not remove the local Instagram cookie file.")
        return
    await message.reply_text(
        "✅ Local Instagram cookies removed." if removed else "No local Instagram cookie file was present."
    )

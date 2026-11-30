"""YouTube video & audio downloader addon for Waguri (/yt, /yta)."""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from config import MAX_FILE_MB, OWNER_ID
from plugins.helpers import get_destination, safe_execute
from plugins.save import StatusBox, get_poster
from plugins.transfer import (
    FILE_LIMIT_FREE_MB,
    FILE_LIMIT_PREMIUM_MB,
    MB,
    _fmt_size,
    _is_premium,
    _progress_cb,
    _safe_local_name,
    _transfer_lock,
)
from storage import DATA_DIR, get_preferences, record_transfer_stats

logger = logging.getLogger(__name__)

_YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
}


def is_valid_youtube_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    if not raw.lower().startswith(("http://", "https://")):
        raw = "https://" + raw
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if host not in _YOUTUBE_HOSTS:
        return False
    return bool(parsed.path and parsed.path != "/")


def _normalize_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw.lower().startswith(("http://", "https://")):
        return "https://" + raw
    return raw


def resolve_youtube_cookiefile() -> str | None:
    """Return a path to a Netscape cookies.txt file if configured via env or /setytcookies."""
    env_path = os.environ.get("YT_COOKIES_FILE", "").strip()
    if env_path and os.path.isfile(env_path) and os.path.getsize(env_path) > 0:
        return env_path

    default_path = os.path.abspath(os.path.join(DATA_DIR, "youtube_cookies.txt"))
    b64 = os.environ.get("YT_COOKIES_B64", "").strip()
    if b64:
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            decoded = base64.b64decode(b64)
            if decoded:
                with open(default_path, "wb") as f:
                    f.write(decoded)
                return default_path
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not decode YT_COOKIES_B64: %s", exc)

    if os.path.isfile(default_path) and os.path.getsize(default_path) > 0:
        return default_path
    return None


def _build_ydl_opts(tmpdir: str, audio_only: bool, has_ffmpeg: bool, progress_hook=None) -> dict:
    outtmpl = os.path.join(tmpdir, "%(title).80s.%(ext)s")
    opts: dict = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": False,
        "writethumbnail": has_ffmpeg,
        "remote_components": ["ejs:github"],
    }
    if progress_hook is not None:
        opts["progress_hooks"] = [progress_hook]
    cookiefile = resolve_youtube_cookiefile()
    if cookiefile:
        opts["cookiefile"] = cookiefile
    proxy = os.environ.get("YT_PROXY", "").strip()
    if proxy:
        opts["proxy"] = proxy

    if audio_only:
        opts["format"] = "ba/b"
        if has_ffmpeg:
            opts["postprocessors"] = [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ]
    else:
        if has_ffmpeg:
            opts["format"] = "bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = "b[ext=mp4]/b/bv*+ba"
    return opts


async def _ytdl_handler(client: Client, message: Message, *, audio_only: bool) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not is_valid_youtube_url(parts[1]):
        cmd = "/yta" if audio_only else "/yt"
        await message.reply_text(
            f"Usage: `{cmd} https://youtube.com/watch?v=...`",
            parse_mode=enums.ParseMode.MARKDOWN,
        )
        return

    try:
        import yt_dlp
    except ImportError:
        await message.reply_text(
            "❌ `yt-dlp` is not installed yet. Add `yt-dlp` to `requirements.txt` and redeploy.",
            parse_mode=enums.ParseMode.MARKDOWN,
        )
        return

    url = _normalize_url(parts[1])
    try:
        target_chat, target_thread = await get_destination(message, OWNER_ID)
    except LookupError:
        target_chat = message.chat.id
        target_thread = getattr(message, "message_thread_id", None)
        if target_thread == 1:
            target_thread = None

    status_box = StatusBox(None, message.reply_text)
    await status_box.update(
        f"🎬 Fetching YouTube {'audio' if audio_only else 'video'} info...",
        force=True,
    )

    tmpdir = tempfile.mkdtemp(prefix="waguri_yt_")
    loop = asyncio.get_running_loop()
    last_hook = {"ts": 0.0}

    def _hook(d: dict) -> None:
        if d.get("status") != "downloading":
            return
        now = time.monotonic()
        if now - last_hook["ts"] < 3.5:
            return
        last_hook["ts"] = now
        downloaded = int(d.get("downloaded_bytes") or 0)
        total = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
        speed = float(d.get("speed") or 0)
        eta = d.get("eta")
        if total > 0:
            pct = min(100, int(downloaded * 100 / total))
            filled = max(0, min(10, pct // 10))
            bar = "█" * filled + "░" * (10 - filled)
            speed_s = f"{_fmt_size(speed)}/s" if speed > 0 else "--"
            eta_s = f"ETA {int(eta)}s" if eta is not None else "ETA --"
            txt = f"⬇️ Downloading from YouTube\n[{bar}] {pct}%\n{_fmt_size(downloaded)} / {_fmt_size(total)} · {speed_s} · {eta_s}"
        else:
            txt = f"⬇️ Downloading from YouTube\n{_fmt_size(downloaded)} downloaded..."
        asyncio.run_coroutine_threadsafe(status_box.update(txt), loop)

    try:
        has_ffmpeg = bool(shutil.which("ffmpeg"))
        ydl_opts = _build_ydl_opts(tmpdir, audio_only=audio_only, has_ffmpeg=has_ffmpeg, progress_hook=_hook)

        async with _transfer_lock:
            def _run_download():
                attempts = [
                    ydl_opts,
                    {
                        **ydl_opts,
                        "format": "ba/b" if audio_only else "b/bv*+ba/best",
                        "extractor_args": {"youtube": {"player_client": ["tv", "web_safari", "mweb"]}},
                    },
                    {
                        **{k: v for k, v in ydl_opts.items() if k != "cookiefile"},
                        "format": "ba/b" if audio_only else "b/bv*+ba/best",
                        "extractor_args": {"youtube": {"player_client": ["android_vr", "ios", "tv_embedded"]}},
                    },
                ]
                last_err = None
                for idx, attempt_opts in enumerate(attempts):
                    opts_copy = dict(attempt_opts)
                    if idx > 0:
                        opts_copy.pop("merge_output_format", None)
                    try:
                        with yt_dlp.YoutubeDL(opts_copy) as ydl:
                            return ydl.extract_info(url, download=True)
                    except yt_dlp.utils.DownloadError as err:
                        last_err = err
                        msg = str(err)
                        if any(tok in msg for tok in ("Requested format is not available", "Sign in to confirm", "The page needs to be reloaded", "HTTP Error 403")):
                            logger.warning("yt-dlp attempt %s failed (%s); trying next client", idx + 1, msg[:120])
                            continue
                        raise
                raise last_err

            info = await asyncio.to_thread(_run_download)
            if not info:
                raise RuntimeError("Could not extract media from this YouTube link.")

            # Find downloaded media file (exclude thumbnail files)
            media_files = [
                f for f in Path(tmpdir).iterdir()
                if f.is_file() and f.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".part", ".ytdl"}
            ]
            if not media_files:
                raise RuntimeError("Download finished, but no output media file was found.")
            media_path = max(media_files, key=lambda p: p.stat().st_size)
            file_size = media_path.stat().st_size

            poster = get_poster(client)
            premium = await _is_premium(poster)
            limit_mb = FILE_LIMIT_PREMIUM_MB if premium else FILE_LIMIT_FREE_MB
            if MAX_FILE_MB:
                limit_mb = min(limit_mb, MAX_FILE_MB)
            if file_size > limit_mb * MB:
                raise RuntimeError(
                    f"Downloaded file is {_fmt_size(file_size)}, which exceeds your {limit_mb} MB upload limit."
                )

            title = str(info.get("title") or media_path.stem).strip()
            duration = int(info.get("duration") or 0)
            uploader = str(info.get("uploader") or info.get("channel") or "").strip()
            width = int(info.get("width") or 0)
            height = int(info.get("height") or 0)

            thumb_candidates = [
                f for f in Path(tmpdir).iterdir()
                if f.is_file() and f.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
            ]
            thumb_path = str(thumb_candidates[0]) if thumb_candidates else None
            if thumb_path and os.path.getsize(thumb_path) > 200 * 1024:
                thumb_path = None

            async def _on_upload_stage(txt: str) -> None:
                await status_box.update(txt)

            await status_box.update(f"⬆️ Uploading {title} ({_fmt_size(file_size)})...", force=True)
            prog = _progress_cb(_on_upload_stage, "⬆️ Uploading to Telegram")

            if audio_only:
                kwargs = {
                    "chat_id": target_chat,
                    "audio": str(media_path),
                    "caption": f"🎵 {title}",
                    "title": title[:64],
                    "performer": uploader[:64] if uploader else None,
                    "duration": duration,
                    "file_name": _safe_local_name(f"{title}{media_path.suffix}") or media_path.name,
                    "message_thread_id": target_thread,
                    "parse_mode": enums.ParseMode.DISABLED,
                }
                if thumb_path:
                    kwargs["thumb"] = thumb_path
                if prog:
                    kwargs["progress"] = prog
                await safe_execute(poster.send_audio, **{k: v for k, v in kwargs.items() if v is not None})
            else:
                kwargs = {
                    "chat_id": target_chat,
                    "video": str(media_path),
                    "caption": f"🎬 {title}",
                    "duration": duration,
                    "width": width,
                    "height": height,
                    "supports_streaming": True,
                    "file_name": _safe_local_name(f"{title}{media_path.suffix}") or media_path.name,
                    "message_thread_id": target_thread,
                    "parse_mode": enums.ParseMode.DISABLED,
                }
                if thumb_path:
                    kwargs["thumb"] = thumb_path
                if prog:
                    kwargs["progress"] = prog
                await safe_execute(poster.send_video, **{k: v for k, v in kwargs.items() if v is not None})

            record_transfer_stats(int(OWNER_ID), files=1, bytes_transferred=file_size)
            await status_box.update(f"✅ Uploaded: {title} ({_fmt_size(file_size)})", force=True)

    except Exception as exc:  # noqa: BLE001
        logger.exception("YouTube download/upload failed")
        err_text = str(exc)
        if any(tok in err_text.lower() for tok in ("sign in to confirm", "cookies", "page needs to be reloaded")):
            err_text += (
                "\n\n💡 Datacenter IPs trigger YouTube bot checks. "
                "Export your YouTube cookies.txt and either reply to it with /setytcookies "
                "or set YT_COOKIES_B64 in your environment variables."
            )
        await status_box.update(f"❌ YouTube transfer failed: {err_text}", force=True)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@Client.on_message(filters.command(["yt", "ytdl"]) & filters.user(OWNER_ID))
async def yt_video_command(client: Client, message: Message):
    await _ytdl_handler(client, message, audio_only=False)


@Client.on_message(filters.command("yta") & filters.user(OWNER_ID))
async def yt_audio_command(client: Client, message: Message):
    await _ytdl_handler(client, message, audio_only=True)


@Client.on_message(filters.command("setytcookies") & filters.user(OWNER_ID))
async def set_yt_cookies_command(client: Client, message: Message):
    reply = getattr(message, "reply_to_message", None)
    doc = getattr(reply, "document", None) if reply else None
    if doc is None:
        await message.reply_text(
            "Reply to your exported `cookies.txt` file with `/setytcookies`.",
            parse_mode=enums.ParseMode.MARKDOWN,
        )
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    dest = os.path.abspath(os.path.join(DATA_DIR, "youtube_cookies.txt"))
    downloaded = await client.download_media(reply, file_name=dest)
    if not downloaded or not os.path.isfile(downloaded) or os.path.getsize(downloaded) == 0:
        await message.reply_text("❌ Failed to save cookies file.")
        return
    if os.path.abspath(downloaded) != dest:
        shutil.move(downloaded, dest)
    content = Path(dest).read_text(encoding="utf-8", errors="ignore")
    yt_lines = [ln for ln in content.splitlines() if ln.strip() and not ln.startswith("#") and "youtube.com" in ln]
    if not yt_lines:
        await message.reply_text(
            "⚠️ File saved, but no `youtube.com` Netscape cookie rows were found inside. "
            "Make sure you exported in **Netscape (`cookies.txt`)** format while signed in to `youtube.com`.",
            parse_mode=enums.ParseMode.MARKDOWN,
        )
        return
    await message.reply_text(
        f"✅ YouTube `cookies.txt` saved ({len(yt_lines)} YouTube cookie entries). Try `/yt <link>` again.",
        parse_mode=enums.ParseMode.MARKDOWN,
    )


@Client.on_message(filters.command("clearytcookies") & filters.user(OWNER_ID))
async def clear_yt_cookies_command(client: Client, message: Message):
    dest = os.path.abspath(os.path.join(DATA_DIR, "youtube_cookies.txt"))
    if os.path.isfile(dest):
        os.remove(dest)
        await message.reply_text("🗑 Saved YouTube `cookies.txt` removed.", parse_mode=enums.ParseMode.MARKDOWN)
    else:
        await message.reply_text("No saved YouTube `cookies.txt` found.")

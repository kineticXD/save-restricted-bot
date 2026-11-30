"""YouTube video & audio downloader addon for Waguri (/yt, /yta)."""
from __future__ import annotations

import asyncio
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
from storage import get_preferences, record_transfer_stats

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


def _build_ydl_opts(tmpdir: str, audio_only: bool, has_ffmpeg: bool, progress_hook=None) -> dict:
    outtmpl = os.path.join(tmpdir, "%(title).80s.%(ext)s")
    opts: dict = {
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "restrictfilenames": False,
        "writethumbnail": has_ffmpeg,
    }
    if progress_hook is not None:
        opts["progress_hooks"] = [progress_hook]

    if audio_only:
        opts["format"] = "bestaudio/best" if has_ffmpeg else "bestaudio[ext=m4a]/bestaudio/best"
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
            opts["format"] = "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best"
            opts["merge_output_format"] = "mp4"
        else:
            opts["format"] = "best[ext=mp4]/best"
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
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    return info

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
        await status_box.update(f"❌ YouTube transfer failed: {exc}", force=True)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@Client.on_message(filters.command(["yt", "ytdl"]) & filters.user(OWNER_ID))
async def yt_video_command(client: Client, message: Message):
    await _ytdl_handler(client, message, audio_only=False)


@Client.on_message(filters.command("yta") & filters.user(OWNER_ID))
async def yt_audio_command(client: Client, message: Message):
    await _ytdl_handler(client, message, audio_only=True)

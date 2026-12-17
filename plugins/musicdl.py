"""Music / Audio Downloader for Waguri (SoundCloud, YouTube, Spotify query, direct audio).

Commands (authorized users / owner):
    /music <URL or song name>   (aliases: /mp3, /song)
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
from pyrogram.types import Message

from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb

logger = logging.getLogger(__name__)
_MUSIC_LOCK = asyncio.Lock()
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0.0.0 Safari/537.36"


def _resolve_spotify_query(url: str) -> str:
    """Resolve a Spotify track URL to 'Artist - Title' via Spotify's public oEmbed endpoint."""
    oembed = f"https://open.spotify.com/oembed?url={urllib.request.quote(url, safe='')}"
    req = urllib.request.Request(oembed, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    title = str(data.get("title") or "").strip()
    return title


def build_music_target(query: str) -> str:
    raw = (query or "").strip()
    if re.match(r"^https?://", raw, re.IGNORECASE):
        host = (urlsplit(raw).hostname or "").lower()
        if "spotify.com" in host:
            try:
                title = _resolve_spotify_query(raw)
                if title:
                    return f"ytsearch1:{title}"
            except Exception as exc:
                logger.warning("Spotify oEmbed failed: %s", exc)
        return raw
    return f"ytsearch1:{raw}"


def _download_mp3_sync(target: str, out_dir: Path, progress_state: dict) -> tuple[Path, dict]:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--newline", "--progress", "--no-colors", "--force-ipv4",
        "--socket-timeout", "15",
        "--retries", "1",
        "--write-info-json",
        "--embed-thumbnail",
        "-x", "--audio-format", "mp3", "--audio-quality", "192K",
        "-o", str(out_dir / "%(title).90s.%(ext)s"),
    ]
    if shutil.which("node"):
        cmd.extend(["--js-runtimes", "node"])
    cmd.append(target)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
    lines: list[str] = []
    assert proc.stdout is not None
    try:
        for raw in proc.stdout:
            line = raw.strip()
            if line:
                lines.append(line)
                if len(lines) > 60:
                    lines.pop(0)
                if "[download]" in line and "%" in line:
                    progress_state["text"] = line.replace("[download]", "").strip()[:70]
        proc.wait(timeout=120)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        raise RuntimeError("Music download timed out.")

    mp3s = sorted(out_dir.glob("*.mp3"), key=lambda f: f.stat().st_size, reverse=True)
    if not mp3s:
        raise RuntimeError("No MP3 output produced. " + (" | ".join(lines[-2:])[:300]))
    info: dict = {}
    info_files = list(out_dir.glob("*.info.json"))
    if info_files:
        try:
            info = json.loads(info_files[0].read_text(encoding="utf-8", errors="replace"))
        except Exception:
            info = {}
    return mp3s[0], info


@Client.on_message(filters.command(["music", "mp3", "song"]) & authorized_filter())
async def music_command(client: Client, message: Message):
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.reply_text(
            "🎵 <b>Music Downloader</b>\n\n"
            "Usage:\n"
            "• <code>/music &lt;song name&gt;</code>\n"
            "• <code>/music &lt;YouTube / SoundCloud / Spotify URL&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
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
    if _MUSIC_LOCK.locked():
        await message.reply_text("⏳ Another music download is already running.")
        return

    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    await status.update("🎵 Searching & downloading audio...", force=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-music-", dir="/tmp"))
    progress_state = {"text": ""}
    try:
        async with _MUSIC_LOCK:
            target = await asyncio.to_thread(build_music_target, parts[1])
            task = asyncio.create_task(asyncio.to_thread(_download_mp3_sync, target, temp_dir, progress_state))
            last = ""
            while not task.done():
                await asyncio.sleep(2.5)
                cur = progress_state.get("text", "")
                if cur and cur != last:
                    last = cur
                    await status.update(f"🎵 {cur}")
            mp3_path, info = await task

            title = str(info.get("title") or mp3_path.stem)[:64]
            performer = str(info.get("artist") or info.get("uploader") or "")[:64]
            duration = int(info.get("duration") or 0)
            progress = _progress_cb(lambda t: status.update(t), f"⬆️ Uploading {title}")
            await status.update(f"⬆️ Uploading MP3: {title}...", force=True)
            await safe_execute(
                client.send_audio,
                chat_id=target_chat,
                audio=str(mp3_path),
                title=title,
                performer=performer or None,
                duration=duration,
                caption=f"🎵 {title}",
                parse_mode=ParseMode.DISABLED,
                message_thread_id=thread_id,
                progress=progress,
            )
            await status.update(f"✅ Uploaded MP3: {title}", force=True)
    except Exception as exc:
        logger.exception("/music failed")
        await status.update(f"❌ Music download failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

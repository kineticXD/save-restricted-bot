"""Video & Audio power tools for Waguri (powered by ffmpeg & yt-dlp).

Commands (authorized users / owner):
    /compress [crf]          — reply to a video to shrink size (default CRF 28)
    /split [part_mb]         — reply to a video/file to split into Telegram-safe parts (default 1900 MB)
    /toaudio [mp3|voice]     — reply to a video/audio to extract MP3 or voice note
    /trim <start> <end>      — reply to a video/audio to cut a clip (e.g. /trim 01:15 03:40)
    /sub [lang]              — reply to a video or pass a YouTube URL to pull subtitles / transcript
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import Message

from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb

logger = logging.getLogger(__name__)
_MEDIA_LOCK = asyncio.Lock()


def _run_cmd_sync(cmd: list[str], timeout: int = 300) -> tuple[int, str]:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, (out or "")
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        raise RuntimeError(f"Operation timed out after {timeout}s.")


def _parse_timestamp(value: str) -> str:
    raw = (value or "").strip()
    if not re.match(r"^\d{1,2}(:\d{1,2}){0,2}(\.\d+)?$", raw):
        raise ValueError(f"Invalid timestamp '{raw}'. Use SS, MM:SS, or HH:MM:SS.")
    return raw


def _get_media_source(message: Message) -> tuple[Message | None, str]:
    for cand in (message, getattr(message, "reply_to_message", None)):
        if not cand:
            continue
        for attr in ("video", "audio", "voice", "document", "animation"):
            obj = getattr(cand, attr, None)
            if obj is not None:
                name = str(getattr(obj, "file_name", "") or f"media_{cand.id}")
                return cand, name
    return None, ""


def _srt_to_plain_text(srt_text: str) -> str:
    lines: list[str] = []
    seen: set[str] = set()
    for raw in srt_text.splitlines():
        line = raw.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        clean = re.sub(r"<[^>]+>", "", line).strip()
        if clean and clean not in seen:
            seen.add(clean)
            lines.append(clean)
    return "\n".join(lines)


def _split_binary_sync(src: Path, out_dir: Path, chunk_bytes: int) -> list[Path]:
    parts: list[Path] = []
    with open(src, "rb") as fh:
        idx = 1
        while True:
            data = fh.read(chunk_bytes)
            if not data:
                break
            p = out_dir / f"{src.name}.part{idx:03d}"
            p.write_bytes(data)
            parts.append(p)
            idx += 1
    return parts


@Client.on_message(filters.command("compress") & authorized_filter())
async def compress_command(client: Client, message: Message):
    src, orig_name = _get_media_source(message)
    if not src:
        await message.reply_text("Reply to a video with <code>/compress</code> (or <code>/compress 30</code> for smaller size).", parse_mode=ParseMode.HTML)
        return
    if not shutil.which("ffmpeg"):
        await message.reply_text("❌ ffmpeg is not installed in this container.")
        return
    args = (message.text or "").split()[1:]
    crf = 28
    if args:
        try:
            crf = max(18, min(40, int(args[0])))
        except ValueError:
            await message.reply_text("❌ CRF must be a number between 18 and 40 (higher = smaller file).")
            return
    if _MEDIA_LOCK.locked():
        await message.reply_text("⏳ Another media job is already running.")
        return

    actor_id = get_actor_id(message)
    target_chat, thread_id = await get_destination(message, actor_id, client=client)
    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-comp-", dir="/tmp"))
    try:
        async with _MEDIA_LOCK:
            await status.update(f"📥 Downloading {orig_name}...", force=True)
            in_path = Path(await client.download_media(src, file_name=str(temp_dir / orig_name)))
            out_path = temp_dir / f"{in_path.stem}_compressed.mp4"
            await status.update(f"🎬 Compressing video (CRF {crf})...", force=True)
            cmd = [
                "ffmpeg", "-y", "-i", str(in_path),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                "-c:a", "aac", "-b:a", "96k",
                "-movflags", "+faststart",
                str(out_path),
            ]
            rc, out = await asyncio.to_thread(_run_cmd_sync, cmd, 600)
            if rc != 0 or not out_path.is_file():
                raise RuntimeError(out[-300:] or "ffmpeg compression failed")
            old_mb = in_path.stat().st_size / (1024 * 1024)
            new_mb = out_path.stat().st_size / (1024 * 1024)
            progress = _progress_cb(lambda t: status.update(t), "⬆️ Uploading compressed video")
            await safe_execute(
                client.send_video,
                chat_id=target_chat,
                video=str(out_path),
                caption=f"🎬 {out_path.name} ({old_mb:.1f} MB → {new_mb:.1f} MB)",
                parse_mode=ParseMode.DISABLED,
                supports_streaming=True,
                message_thread_id=thread_id,
                progress=progress,
            )
            await status.update(f"✅ Compressed: {old_mb:.1f} MB → {new_mb:.1f} MB", force=True)
    except Exception as exc:
        logger.exception("/compress failed")
        await status.update(f"❌ Compression failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("split") & authorized_filter())
async def split_command(client: Client, message: Message):
    src, orig_name = _get_media_source(message)
    if not src:
        await message.reply_text("Reply to a large video/file with <code>/split [MB]</code> (default 1900 MB).", parse_mode=ParseMode.HTML)
        return
    args = (message.text or "").split()[1:]
    part_mb = 1900
    if args:
        try:
            part_mb = max(5, min(1950, int(args[0])))
        except ValueError:
            await message.reply_text("❌ Part size must be in MB (5–1950).")
            return
    if _MEDIA_LOCK.locked():
        await message.reply_text("⏳ Another media job is already running.")
        return

    actor_id = get_actor_id(message)
    target_chat, thread_id = await get_destination(message, actor_id, client=client)
    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-split-", dir="/tmp"))
    try:
        async with _MEDIA_LOCK:
            await status.update(f"📥 Downloading {orig_name}...", force=True)
            in_path = Path(await client.download_media(src, file_name=str(temp_dir / orig_name)))
            out_dir = temp_dir / "parts"
            out_dir.mkdir(exist_ok=True)
            parts = await asyncio.to_thread(_split_binary_sync, in_path, out_dir, part_mb * 1024 * 1024)
            for idx, part in enumerate(parts, start=1):
                await status.update(f"⬆️ Uploading part {idx}/{len(parts)}: {part.name}...", force=True)
                await safe_execute(
                    client.send_document,
                    chat_id=target_chat,
                    document=str(part),
                    caption=f"🧩 Part {idx}/{len(parts)} — {part.name}",
                    parse_mode=ParseMode.DISABLED,
                    message_thread_id=thread_id,
                )
            await status.update(f"✅ Split into {len(parts)} part(s) of up to {part_mb} MB.", force=True)
    except Exception as exc:
        logger.exception("/split failed")
        await status.update(f"❌ Split failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("toaudio") & authorized_filter())
async def toaudio_command(client: Client, message: Message):
    src, orig_name = _get_media_source(message)
    if not src:
        await message.reply_text("Reply to a video/audio with <code>/toaudio</code> (or <code>/toaudio voice</code>).", parse_mode=ParseMode.HTML)
        return
    if not shutil.which("ffmpeg"):
        await message.reply_text("❌ ffmpeg is not installed.")
        return
    mode = "voice" if "voice" in (message.text or "").lower().split()[1:] else "mp3"
    actor_id = get_actor_id(message)
    target_chat, thread_id = await get_destination(message, actor_id, client=client)
    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-aud-", dir="/tmp"))
    try:
        async with _MEDIA_LOCK:
            await status.update("📥 Downloading media...", force=True)
            in_path = Path(await client.download_media(src, file_name=str(temp_dir / orig_name)))
            if mode == "voice":
                out_path = temp_dir / f"{in_path.stem}.ogg"
                cmd = ["ffmpeg", "-y", "-i", str(in_path), "-vn", "-c:a", "libopus", "-b:a", "48k", str(out_path)]
            else:
                out_path = temp_dir / f"{in_path.stem}.mp3"
                cmd = ["ffmpeg", "-y", "-i", str(in_path), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(out_path)]
            await status.update(f"🎧 Converting to {mode.upper()}...", force=True)
            rc, out = await asyncio.to_thread(_run_cmd_sync, cmd, 300)
            if rc != 0 or not out_path.is_file():
                raise RuntimeError(out[-300:] or "ffmpeg conversion failed")
            if mode == "voice":
                await safe_execute(client.send_voice, chat_id=target_chat, voice=str(out_path), message_thread_id=thread_id)
            else:
                await safe_execute(client.send_audio, chat_id=target_chat, audio=str(out_path), title=in_path.stem[:64], message_thread_id=thread_id)
            await status.update(f"✅ Converted to {mode.upper()}: {out_path.name}", force=True)
    except Exception as exc:
        logger.exception("/toaudio failed")
        await status.update(f"❌ Audio conversion failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("trim") & authorized_filter())
async def trim_command(client: Client, message: Message):
    src, orig_name = _get_media_source(message)
    args = (message.text or "").split()[1:]
    if not src or len(args) < 2:
        await message.reply_text("Reply to a video/audio with <code>/trim 01:15 03:40</code>", parse_mode=ParseMode.HTML)
        return
    if not shutil.which("ffmpeg"):
        await message.reply_text("❌ ffmpeg is not installed.")
        return
    try:
        start_ts = _parse_timestamp(args[0])
        end_ts = _parse_timestamp(args[1])
    except ValueError as exc:
        await message.reply_text(f"❌ {exc}")
        return
    actor_id = get_actor_id(message)
    target_chat, thread_id = await get_destination(message, actor_id, client=client)
    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-trim-", dir="/tmp"))
    try:
        async with _MEDIA_LOCK:
            await status.update("📥 Downloading media...", force=True)
            in_path = Path(await client.download_media(src, file_name=str(temp_dir / orig_name)))
            out_path = temp_dir / f"{in_path.stem}_clip{in_path.suffix or '.mp4'}"
            await status.update(f"✂️ Trimming {start_ts} → {end_ts}...", force=True)
            cmd = ["ffmpeg", "-y", "-ss", start_ts, "-to", end_ts, "-i", str(in_path), "-c", "copy", str(out_path)]
            rc, out = await asyncio.to_thread(_run_cmd_sync, cmd, 300)
            if rc != 0 or not out_path.is_file():
                raise RuntimeError(out[-300:] or "ffmpeg trim failed")
            if out_path.suffix.lower() in {".mp4", ".mkv", ".mov", ".webm"}:
                await safe_execute(client.send_video, chat_id=target_chat, video=str(out_path), caption=f"✂️ Clip {start_ts}–{end_ts}", parse_mode=ParseMode.DISABLED, supports_streaming=True, message_thread_id=thread_id)
            else:
                await safe_execute(client.send_document, chat_id=target_chat, document=str(out_path), caption=f"✂️ Clip {start_ts}–{end_ts}", parse_mode=ParseMode.DISABLED, message_thread_id=thread_id)
            await status.update(f"✅ Trimmed clip uploaded ({start_ts}–{end_ts}).", force=True)
    except Exception as exc:
        logger.exception("/trim failed")
        await status.update(f"❌ Trim failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("sub") & authorized_filter())
async def sub_command(client: Client, message: Message):
    args = (message.text or "").split()[1:]
    actor_id = get_actor_id(message)
    target_chat, thread_id = await get_destination(message, actor_id, client=client)
    url_arg = next((a for a in args if a.startswith(("http://", "https://"))), "")
    lang = next((a for a in args if not a.startswith(("http://", "https://"))), "en")

    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-sub-", dir="/tmp"))
    try:
        if url_arg:
            await status.update(f"📝 Fetching subtitles ({lang})...", force=True)
            cmd = [
                sys.executable, "-m", "yt_dlp",
                "--skip-download", "--write-subs", "--write-auto-subs",
                "--sub-lang", lang, "--convert-subs", "srt",
                "--force-ipv4", "--no-playlist",
                "-o", str(temp_dir / "%(title).60s.%(ext)s"),
                url_arg,
            ]
            rc, out = await asyncio.to_thread(_run_cmd_sync, cmd, 90)
            srts = list(temp_dir.glob("*.srt"))
            if not srts:
                raise RuntimeError("No subtitles found for that URL/language.")
            srt = srts[0]
            txt_path = temp_dir / f"{srt.stem}.txt"
            txt_path.write_text(_srt_to_plain_text(srt.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
            await safe_execute(client.send_document, chat_id=target_chat, document=str(srt), caption=f"📝 Subtitles ({lang}): {srt.name}", parse_mode=ParseMode.DISABLED, message_thread_id=thread_id)
            await safe_execute(client.send_document, chat_id=target_chat, document=str(txt_path), caption=f"📄 Clean Transcript: {txt_path.name}", parse_mode=ParseMode.DISABLED, message_thread_id=thread_id)
            await status.update("✅ Subtitles & transcript uploaded.", force=True)
            return

        src, orig_name = _get_media_source(message)
        if not src:
            await message.reply_text("Usage: <code>/sub &lt;YouTube URL&gt; [en]</code> or reply to a video with <code>/sub</code>.", parse_mode=ParseMode.HTML)
            return
        if not shutil.which("ffmpeg"):
            await message.reply_text("❌ ffmpeg is not installed.")
            return
        await status.update("📥 Downloading video to extract subtitles...", force=True)
        in_path = Path(await client.download_media(src, file_name=str(temp_dir / orig_name)))
        srt_path = temp_dir / f"{in_path.stem}.srt"
        cmd = ["ffmpeg", "-y", "-i", str(in_path), "-map", "0:s:0", str(srt_path)]
        rc, _ = await asyncio.to_thread(_run_cmd_sync, cmd, 120)
        if rc != 0 or not srt_path.is_file():
            raise RuntimeError("No embedded subtitle stream found in this video.")
        await safe_execute(client.send_document, chat_id=target_chat, document=str(srt_path), caption=f"📝 Embedded subtitles: {srt_path.name}", parse_mode=ParseMode.DISABLED, message_thread_id=thread_id)
        await status.update("✅ Embedded subtitles extracted.", force=True)
    except Exception as exc:
        logger.exception("/sub failed")
        await status.update(f"❌ Subtitle extraction failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

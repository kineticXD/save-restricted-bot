"""YouTube downloader for Waguri.

Commands (owner only):
    /ytdl <YouTube URL> [best|2160p|1440p|1080p|720p|480p|360p|audio]
    /ytstatus
    /setytcookies  (reply to a Netscape cookies.txt document)
    /clearytcookies

The PO-token plugin talks to a local bgutil provider started by the Docker image.
Cookies are optional; keep them in YT_COOKIES_B64 or on a persistent DATA_DIR volume.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import html
import logging
from importlib.metadata import PackageNotFoundError, version as package_version
import os
import re
import shutil
import json
import signal
import socket
import subprocess
import sys
import time
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from PIL import Image
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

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
COOKIE_PATH = Path(os.environ.get("YT_COOKIES_FILE", str(DATA_DIR / "youtube_cookies.txt")))
POT_PROVIDER_URL = os.environ.get("YTDL_POT_PROVIDER_URL", "http://127.0.0.1:4416").rstrip("/")
MAX_YT_FILE_MB = max(0, int(os.environ.get("YT_MAX_FILE_MB", "0") or 0))
DOWNLOAD_TIMEOUT = max(10, int(os.environ.get("YT_SOCKET_TIMEOUT", "25") or 25))

_DOWNLOAD_LOCK = asyncio.Lock()
_COOKIE_LOCK = threading.Lock()
_YTDL_CANCEL_EVENTS: dict[int, asyncio.Event] = {}
_YTDL_PENDING_URLS: dict[str, tuple[int, str]] = {}


def _prepare_yt_thumbnail(downloaded_path: Path, attempt_dir: Path) -> str | None:
    candidates = [
        p for p in attempt_dir.iterdir()
        if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}
    ]
    if not candidates:
        return None
    src_thumb = max(candidates, key=lambda x: x.stat().st_mtime)
    out_path = attempt_dir / "yt_thumb.jpg"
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


class YouTubeDownloadFailed(RuntimeError):
    """Raised after all configured extraction strategies have failed."""


def _is_netscape_cookie_text(raw: bytes) -> bool:
    if not raw or len(raw) > 2 * 1024 * 1024:
        return False
    try:
        text = raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return False
    if "# Netscape HTTP Cookie File" in text or "# HTTP Cookie File" in text:
        return True
    # Some exporters omit the comment header but still use Netscape's 7-column format.
    for line in text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        columns = line.split("\t")
        if len(columns) >= 7 and "youtube.com" in columns[0].lower():
            return True
    return False


def _atomic_cookie_write(raw: bytes) -> Path:
    if not _is_netscape_cookie_text(raw):
        raise ValueError(
            "The file is not a valid Netscape cookies.txt export. Export cookies in Netscape format."
        )
    COOKIE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = COOKIE_PATH.with_name(COOKIE_PATH.name + ".tmp")
    tmp_path.write_bytes(raw)
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    os.replace(tmp_path, COOKIE_PATH)
    try:
        os.chmod(COOKIE_PATH, 0o600)
    except OSError:
        pass
    return COOKIE_PATH


def _cookie_file_from_environment() -> Path | None:
    """Decode YT_COOKIES_B64 once per call, without ever logging cookie contents."""
    encoded = os.environ.get("YT_COOKIES_B64", "").strip()
    if encoded:
        compact = re.sub(r"\s+", "", encoded)
        compact += "=" * ((4 - len(compact) % 4) % 4)
        try:
            raw = base64.b64decode(compact, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("YT_COOKIES_B64 is not valid Base64.") from exc
        if not _is_netscape_cookie_text(raw):
            raise ValueError("YT_COOKIES_B64 decoded, but it is not a Netscape cookies.txt file.")
        digest = hashlib.sha256(raw).hexdigest()
        with _COOKIE_LOCK:
            current_digest = None
            try:
                current_digest = hashlib.sha256(COOKIE_PATH.read_bytes()).hexdigest()
            except OSError:
                pass
            if current_digest != digest:
                _atomic_cookie_write(raw)
        return COOKIE_PATH

    if COOKIE_PATH.is_file():
        try:
            raw = COOKIE_PATH.read_bytes()
        except OSError:
            return None
        if not raw:
            return None
        if not _is_netscape_cookie_text(raw):
            raise ValueError("The saved cookie file is not a valid Netscape cookies.txt export.")
        return COOKIE_PATH
    return None


def _provider_is_reachable() -> bool:
    try:
        parsed = urlsplit(POT_PROVIDER_URL)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=1.2):
            return True
    except (OSError, ValueError):
        return False


def _validate_youtube_url(value: str) -> str:
    candidate = (value or "").strip().strip("<>[](){}.,;\"'")
    if not candidate:
        raise ValueError("Send a YouTube URL after the command.")
    if not re.match(r"^https?://", candidate, re.IGNORECASE):
        candidate = "https://" + candidate
    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise ValueError("That URL is not valid.") from exc
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = (
        host == "youtu.be"
        or host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
        or host.endswith(".youtube-nocookie.com")
    )
    if parsed.scheme not in {"http", "https"} or not allowed or not parsed.path:
        raise ValueError("Only YouTube video, Shorts and youtu.be links are supported.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing login credentials are not accepted.")
    return candidate


def _parse_quality(message: Message) -> tuple[str, str]:
    command = getattr(message, "command", None) or []
    args = [str(item).strip() for item in command[1:] if str(item).strip()]
    if not args:
        # Fall back to raw text for client versions which don't populate .command.
        args = (message.text or "").split()[1:]
    if not args:
        raise ValueError(
            "Usage: <code>/ytdl URL [best|1080p|720p|480p|360p|audio]</code>"
        )

    url = _validate_youtube_url(args[0])
    quality = args[1].lower() if len(args) > 1 else ""
    allowed = {"", "best", "2160p", "1440p", "1080p", "720p", "480p", "360p", "audio"}
    if quality not in allowed:
        raise ValueError("Quality must be best, 2160p, 1440p, 1080p, 720p, 480p, 360p or audio.")
    return url, quality


def _format_selector(quality: str) -> str:
    if quality == "audio":
        return "bestaudio/best"
    if quality == "best":
        return "bv*+ba/best"
    height = int(quality[:-1])
    return f"bv*[height<={height}]+ba/b[height<={height}]/best[height<={height}]/best"


class _AttemptLogger:
    """Forward useful yt-dlp diagnostics to Railway without dumping noisy trace logs."""

    def __init__(self, attempt_label: str):
        self.attempt_label = attempt_label
        self.recent: list[str] = []

    def _keep(self, level: str, message: object) -> None:
        text = str(message).strip()
        if not text:
            return
        self.recent.append(text[:900])
        if len(self.recent) > 30:
            del self.recent[:10]
        lower = text.lower()
        important = (
            "po token", "[pot", "player_client", "player client", "extractor",
            "sign in", "bot", "requested format", "page needs to be reloaded",
            "javascript", "ejs", "403", "429", "error", "warning",
        )
        if level != "debug" or any(token in lower for token in important):
            target = logger.warning if level == "warning" else logger.error if level == "error" else logger.info
            target("[yt-dlp][%s] %s", self.attempt_label, text[:900])

    def debug(self, message):
        self._keep("debug", message)

    def warning(self, message):
        self._keep("warning", message)

    def error(self, message):
        self._keep("error", message)


def _find_downloaded_file(info: dict, output_dir: Path) -> Path | None:
    candidates: list[Path] = []
    for key in ("filepath", "_filename"):
        value = info.get(key) if isinstance(info, dict) else None
        if value:
            candidates.append(Path(value))
    requested = info.get("requested_downloads", []) if isinstance(info, dict) else []
    if isinstance(requested, list):
        for entry in requested:
            if isinstance(entry, dict) and entry.get("filepath"):
                candidates.append(Path(entry["filepath"]))
    for path in candidates:
        if path.is_file() and not path.name.endswith((".part", ".ytdl")):
            return path

    files = [
        path for path in output_dir.iterdir()
        if path.is_file() and not path.name.endswith((".part", ".ytdl", ".temp", ".jpg", ".jpeg", ".png", ".webp"))
    ]
    return max(files, key=lambda item: item.stat().st_mtime) if files else None


def _classify_failure(error: str) -> str:
    lower = error.lower()
    if "sign in to confirm you're not a bot" in lower or "sign in to confirm you’re not a bot" in lower:
        return "YouTube bot-verification challenge (cookies/IP/client attestation)"
    if "page needs to be reloaded" in lower:
        return "YouTube requested a page reload (player-client extraction failure)"
    if "requested format is not available" in lower or "requested format not available" in lower:
        return "No compatible formats returned by this player client"
    if "po token" in lower or "pot provider" in lower:
        return "PO-token provider or attestation failure"
    if "http error 403" in lower or "403 forbidden" in lower:
        return "YouTube rejected the media request (403)"
    if "http error 429" in lower or "too many requests" in lower:
        return "YouTube rate-limited this server (429)"
    return "yt-dlp extraction/download error"


def _build_attempts(cookie_path: Path | None) -> list[tuple[str, Path | None, str]]:
    attempts: list[tuple[str, Path | None, str]] = []
    if cookie_path:
        attempts.extend([
            ("mweb", cookie_path, "mweb + cookies + PO token"),
            ("web_safari", cookie_path, "web_safari + cookies + PO token"),
            # The tv client does not use the same GVS PO-token flow. Try it only
            # with a cookie jar, since anonymous tv results can be restricted/DRM-only.
            ("tv", cookie_path, "tv + cookies (no GVS PO token required)"),
        ])
    attempts.extend([
        ("mweb", None, "mweb without cookies + PO token"),
        ("web_safari", None, "web_safari without cookies + PO token"),
    ])
    # android_vr does not require a PO token, though it has known content limitations.
    attempts.append(("android_vr", None, "android_vr without cookies (no PO token required)"))
    return attempts


def _kill_process_tree(proc: subprocess.Popen) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=3)
    except Exception:
        pass


def _build_ytdlp_cli_cmd(
    url: str,
    quality: str,
    attempt_dir: Path,
    player_client: str,
    cookies: Path | None,
    provider_up: bool = True,
) -> list[str]:
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist",
        "--newline",
        "--progress",
        "--no-colors",
        "--no-part",
        "--no-continue",
        "--force-ipv4",
        "--write-thumbnail",
        "--write-info-json",
        "--force-overwrites",
        "--socket-timeout", str(min(DOWNLOAD_TIMEOUT, 15)),
        "--retries", "1",
        "--fragment-retries", "2",
        "--extractor-retries", "1",
        "--file-access-retries", "2",
        "--concurrent-fragments", "4",
        "--extractor-args", f"youtube:player_client={player_client}",
        "-f", _format_selector(quality),
        "-o", str(attempt_dir / "%(title).100s [%(id)s].%(ext)s"),
    ]
    if shutil.which("node"):
        cmd.extend(["--js-runtimes", "node"])
    if provider_up and player_client in {"mweb", "web_safari", "web"}:
        cmd.extend(["--extractor-args", f"youtubepot-bgutilhttp:base_url={POT_PROVIDER_URL}"])
    if cookies:
        cookie_copy = attempt_dir / "cookies_attempt.txt"
        try:
            shutil.copy2(cookies, cookie_copy)
            cmd.extend(["--cookies", str(cookie_copy)])
        except OSError:
            cmd.extend(["--cookies", str(cookies)])
    if quality == "audio":
        cmd.extend(["-x", "--audio-format", "mp3", "--audio-quality", "192K"])
    else:
        cmd.extend(["--merge-output-format", "mp4"])
    if MAX_YT_FILE_MB:
        cmd.extend(["--max-filesize", f"{MAX_YT_FILE_MB}M"])
    cmd.append(url)
    return cmd


def _download_sync(url: str, quality: str, root_dir: Path, cookie_path: Path | None, progress_state: dict, cancel_event: asyncio.Event | None = None) -> tuple[Path, dict]:
    if yt_dlp is None:
        raise YouTubeDownloadFailed("yt-dlp is not installed. Rebuild the Railway Docker image.")

    attempts = _build_attempts(cookie_path)
    failures: list[str] = []
    client_timeout = max(25, int(os.environ.get("YT_CLIENT_TIMEOUT", "60") or 60))
    provider_up = _provider_is_reachable()
    logger.info(
        "Starting YouTube extraction (subprocess): quality=%s cookies=%s provider=%s yt-dlp=%s attempts=%s",
        quality,
        bool(cookie_path),
        "reachable" if provider_up else "NOT_REACHABLE",
        getattr(getattr(yt_dlp, "version", None), "__version__", "unknown"),
        len(attempts),
    )

    for index, (player_client, cookies, label) in enumerate(attempts, start=1):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("YouTube download cancelled by user.")

        attempt_dir = root_dir / f"attempt_{index}_{player_client}"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        progress_state["text"] = f"Trying YouTube player client {player_client} ({index}/{len(attempts)})..."
        cmd = _build_ytdlp_cli_cmd(url, quality, attempt_dir, player_client, cookies, provider_up=provider_up)
        logger.info("YouTube attempt %s/%s: client=%s cookies=%s", index, len(attempts), player_client, bool(cookies))

        proc: subprocess.Popen | None = None
        output_lines: list[str] = []
        started_dl = threading.Event()
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                errors="replace",
                start_new_session=True,
            )

            def _reader() -> None:
                assert proc is not None and proc.stdout is not None
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    output_lines.append(line)
                    if len(output_lines) > 120:
                        output_lines.pop(0)
                    if "[download]" in line and "%" in line:
                        started_dl.set()
                        clean = re.sub(r"\s+", " ", line.replace("[download]", "")).strip()[:80]
                        progress_state["text"] = f"Downloading with {player_client} ({index}/{len(attempts)}) — {clean}"
                    elif "[Merger]" in line or "[ExtractAudio]" in line:
                        started_dl.set()
                        progress_state["text"] = f"Processing with {player_client}..."

            reader = threading.Thread(target=_reader, daemon=True)
            reader.start()

            extract_deadline = time.monotonic() + client_timeout
            total_deadline = time.monotonic() + max(180, client_timeout * 5)
            while proc.poll() is None:
                if cancel_event and cancel_event.is_set():
                    _kill_process_tree(proc)
                    raise RuntimeError("YouTube download cancelled by user.")
                now = time.monotonic()
                if not started_dl.is_set() and now > extract_deadline:
                    _kill_process_tree(proc)
                    raise TimeoutError(f"Client {player_client} timed out during extraction ({client_timeout}s)")
                if now > total_deadline:
                    _kill_process_tree(proc)
                    raise TimeoutError(f"Client {player_client} exceeded total download timeout")
                time.sleep(0.3)

            reader.join(timeout=2)
            if proc.returncode != 0:
                tail = " | ".join(output_lines[-4:]) or f"yt-dlp exited with code {proc.returncode}"
                raise RuntimeError(tail[:700])

            info: dict = {}
            info_files = list(attempt_dir.glob("*.info.json"))
            if info_files:
                try:
                    info = json.loads(info_files[0].read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    info = {}
            downloaded = _find_downloaded_file(info, attempt_dir)
            if not downloaded:
                media_candidates = [
                    f for f in attempt_dir.iterdir()
                    if f.is_file() and f.suffix.lower() in {".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".opus"}
                ]
                if media_candidates:
                    downloaded = max(media_candidates, key=lambda f: f.stat().st_size)
            if not downloaded:
                raise RuntimeError("yt-dlp finished, but no output media file was found")
            if MAX_YT_FILE_MB and downloaded.stat().st_size > MAX_YT_FILE_MB * 1024 * 1024:
                raise RuntimeError(f"Downloaded file exceeds YT_MAX_FILE_MB={MAX_YT_FILE_MB}")
            logger.info(
                "YouTube attempt %s succeeded: client=%s file=%s bytes=%s",
                index, player_client, downloaded.name, downloaded.stat().st_size,
            )
            return downloaded, info
        except Exception as exc:  # noqa: BLE001
            if proc is not None and proc.poll() is None:
                _kill_process_tree(proc)
            if cancel_event and cancel_event.is_set():
                raise
            raw_error = str(exc).strip() or type(exc).__name__
            category = _classify_failure(raw_error)
            short_error = raw_error.replace("\n", " ")[:700]
            failures.append(f"{label}: {category}: {short_error}")
            logger.warning(
                "YouTube attempt %s/%s FAILED: client=%s cookies=%s category=%s error=%s",
                index, len(attempts), player_client, bool(cookies), category, short_error,
            )
            for leftover in attempt_dir.iterdir():
                if leftover.is_file():
                    try:
                        leftover.unlink()
                    except OSError:
                        pass

    diagnostic = "\n".join(f"{i}. {line}" for i, line in enumerate(failures, start=1))
    raise YouTubeDownloadFailed(
        "All YouTube extraction strategies failed. Check Railway logs for the per-client details.\n"
        + diagnostic[:2600]
    )


def _update_progress(state: dict, data: dict, player_client: str, index: int, total: int, cancel_event: asyncio.Event | None = None) -> None:
    if cancel_event and cancel_event.is_set():
        raise RuntimeError('YouTube download cancelled by user.')
    status = data.get("status")
    if status == "downloading":
        percent = str(data.get("_percent_str", "")).strip()
        speed = str(data.get("_speed_str", "")).strip()
        eta = str(data.get("_eta_str", "")).strip()
        state["text"] = (
            f"Downloading with {player_client} ({index}/{total}) — {percent}"
            + (f" · {speed}" if speed and speed != "N/A" else "")
            + (f" · ETA {eta}" if eta and eta != "N/A" else "")
        )
    elif status == "finished":
        state["text"] = f"Download complete with {player_client}; processing file..."


def _status_command_help() -> str:
    if yt_dlp is None:
        version = "not installed"
    else:
        version = getattr(getattr(yt_dlp, "version", None), "__version__", "unknown")
    try:
        pot_plugin = package_version("bgutil-ytdlp-pot-provider")
    except PackageNotFoundError:
        pot_plugin = "missing"
    try:
        cookies = _cookie_file_from_environment()
        cookie_label = "loaded" if cookies else "not configured"
    except Exception as exc:  # noqa: BLE001
        cookie_label = f"invalid ({type(exc).__name__})"
    return (
        "<b>YOUTUBE DOWNLOADER STATUS</b>\n\n"
        f"yt-dlp: <code>{version}</code>\n"
        f"PO-token Python plugin: <code>{pot_plugin}</code>\n"
        f"Node.js: <code>{'available' if shutil.which('node') else 'missing'}</code>\n"
        f"FFmpeg: <code>{'available' if shutil.which('ffmpeg') else 'missing'}</code>\n"
        f"PO-token server ({html.escape(POT_PROVIDER_URL)}): <code>{'reachable' if _provider_is_reachable() else 'not reachable'}</code>\n"
        f"YouTube cookies: <code>{cookie_label}</code>\n\n"
        "Use <code>/ytdl URL [best|1080p|720p|480p|360p|audio]</code>."
    )


@Client.on_message(filters.command(["ytdl", "yt"]) & authorized_filter())
async def youtube_download_command(client: Client, message: Message):
    if yt_dlp is None:
        await message.reply_text("❌ yt-dlp is missing. Rebuild the Railway Docker image after applying the updated requirements.txt.")
        return

    try:
        url, quality = _parse_quality(message)
    except ValueError as exc:
        await message.reply_text(str(exc), parse_mode=ParseMode.HTML)
        return

    actor_id = get_actor_id(message)
    if not quality:
        import secrets as _secrets
        token = _secrets.token_hex(4)
        _YTDL_PENDING_URLS[token] = (actor_id, url)
        if len(_YTDL_PENDING_URLS) > 100:
            _YTDL_PENDING_URLS.pop(next(iter(_YTDL_PENDING_URLS)))
        await message.reply_text(
            "🎬 <b>Choose YouTube quality:</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("Best", callback_data=f"ytdl_pick:{token}:best"),
                    InlineKeyboardButton("1080p", callback_data=f"ytdl_pick:{token}:1080p"),
                    InlineKeyboardButton("720p", callback_data=f"ytdl_pick:{token}:720p"),
                ],
                [
                    InlineKeyboardButton("480p", callback_data=f"ytdl_pick:{token}:480p"),
                    InlineKeyboardButton("🎵 MP3 Audio", callback_data=f"ytdl_pick:{token}:audio"),
                    InlineKeyboardButton("❌ Cancel", callback_data=f"ytdl_pick:{token}:cancel"),
                ],
            ]),
        )
        return

    await _run_ytdl_job(client, message, actor_id, url, quality)


async def _run_ytdl_job(client: Client, message: Message, actor_id: int, url: str, quality: str) -> None:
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
        await message.reply_text("⏳ Another YouTube download is already running. Try again when it finishes.")
        return

    cancel_ev = asyncio.Event()
    _YTDL_CANCEL_EVENTS[actor_id] = cancel_ev
    status_box = StatusBox(
        None,
        message.reply_text,
        owner_key=actor_id,
        markup_fn=lambda: InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Cancel", callback_data=f"ytdl_cancel:{actor_id}")]]),
    )
    await status_box.update("🔎 Checking the YouTube link and preparing extraction...", force=True)
    temp_root = Path(tempfile.mkdtemp(prefix="waguri-ytdl-", dir="/tmp"))
    progress_state = {"text": "Starting yt-dlp..."}
    import time as _time
    yt_started = _time.monotonic()
    try:
        cookie_path = _cookie_file_from_environment()
        async with _DOWNLOAD_LOCK:
            download_task = asyncio.create_task(
                asyncio.to_thread(_download_sync, url, quality, temp_root, cookie_path, progress_state, cancel_ev)
            )
            last_status = ""
            while not download_task.done():
                await asyncio.sleep(3)
                latest = progress_state.get("text", "")
                if latest:
                    elapsed = int(_time.monotonic() - yt_started)
                    line = f"⏬ {latest} • {elapsed}s"
                    if line != last_status:
                        last_status = line
                        await status_box.update(line)
            downloaded, info = await download_task

        file_size = downloaded.stat().st_size
        title = str(info.get("title") or downloaded.stem)
        caption = title[:1024]
        thumb_path = _prepare_yt_thumbnail(downloaded, downloaded.parent)

        async def on_upload_stage(text: str):
            await status_box.update(text)

        progress = _progress_cb(on_upload_stage, f"⬆️ Uploading {title[:40]}")
        common = {
            "chat_id": target_chat,
            "caption": caption,
            "parse_mode": ParseMode.DISABLED,
            "message_thread_id": thread_id,
            "progress": progress,
        }
        suffix = downloaded.suffix.lower()
        if quality == "audio" or suffix in {".mp3", ".m4a", ".opus"}:
            t_key = _thumb_param_name(client.send_audio)
            if thumb_path and t_key:
                common[t_key] = thumb_path
            await safe_execute(
                client.send_audio,
                audio=str(downloaded),
                title=title[:64],
                duration=int(info.get("duration") or 0),
                **common,
            )
        elif suffix == ".mp4":
            t_key = _thumb_param_name(client.send_video)
            if thumb_path and t_key:
                common[t_key] = thumb_path
            w = int(info.get("width") or 0)
            h = int(info.get("height") or 0)
            extra_dims = {"width": w, "height": h} if (w > 0 and h > 0) else {}
            await safe_execute(
                client.send_video,
                video=str(downloaded),
                duration=int(info.get("duration") or 0),
                supports_streaming=True,
                **extra_dims,
                **common,
            )
        else:
            t_key = _thumb_param_name(client.send_document)
            if thumb_path and t_key:
                common[t_key] = thumb_path
            await safe_execute(client.send_document, document=str(downloaded), **common)

        status_box.markup_fn = None
        await status_box.update(
            f"✅ YouTube download uploaded.\nTitle: {title[:180]}\nSize: {file_size / (1024 * 1024):.1f} MB",
            force=True,
        )
    except YouTubeDownloadFailed as exc:
        status_box.markup_fn = None
        logger.error("YouTube download exhausted all attempts: %s", str(exc)[:2600])
        await status_box.update(f"❌ YouTube download failed.\n{str(exc)[:700]}", force=True)
    except Exception as exc:  # noqa: BLE001
        status_box.markup_fn = None
        logger.exception("/ytdl command failed")
        await status_box.update(f"❌ YouTube download/upload failed: {str(exc)[:700]}", force=True)
    finally:
        _YTDL_CANCEL_EVENTS.pop(actor_id, None)
        shutil.rmtree(temp_root, ignore_errors=True)


@Client.on_callback_query(authorized_filter() & filters.regex(r"^ytdl_pick:"))
async def ytdl_picker_callback(client: Client, query: CallbackQuery):
    _, token, quality = query.data.split(":", 2)
    entry = _YTDL_PENDING_URLS.pop(token, None)
    if not entry:
        await query.answer("This picker expired. Run /ytdl again.", show_alert=True)
        return
    owner_id, url = entry
    if get_actor_id(query) != owner_id:
        await query.answer("Only the requester can choose quality.", show_alert=True)
        return
    await query.answer()
    if quality == "cancel":
        await query.message.edit_text("🛑 YouTube download cancelled.")
        return
    await query.message.delete()
    await _run_ytdl_job(client, query.message, owner_id, url, quality)


@Client.on_callback_query(authorized_filter() & filters.regex(r"^ytdl_cancel:"))
async def ytdl_cancel_callback(client: Client, query: CallbackQuery):
    target_uid = int(query.data.split(":", 1)[1])
    if get_actor_id(query) != target_uid:
        await query.answer("Only the requester can cancel.", show_alert=True)
        return
    ev = _YTDL_CANCEL_EVENTS.get(target_uid)
    if ev:
        ev.set()
        await query.answer("Cancellation requested.")
    else:
        await query.answer("Download already finished.")


@Client.on_message(filters.command("ytstatus") & authorized_filter())
async def youtube_status_command(client: Client, message: Message):
    await message.reply_text(_status_command_help(), parse_mode=ParseMode.HTML, disable_web_page_preview=True)


@Client.on_message(filters.command("setytcookies") & filters.user(OWNER_ID))
async def set_youtube_cookies_command(client: Client, message: Message):
    # Cookie jars contain reusable account credentials. Only accept uploads in
    # the owner's private chat so they are not exposed in a group history.
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    if int(chat_id or 0) != int(OWNER_ID):
        await message.reply_text("For security, send the cookies.txt file directly to this bot in a private chat.")
        return

    source = getattr(message, "reply_to_message", None)
    document = getattr(source, "document", None) if source else None
    if not document:
        await message.reply_text(
            "Reply to a <code>cookies.txt</code> Netscape-format document with <code>/setytcookies</code>.\n"
            "For persistence across redeploys, set <code>YT_COOKIES_B64</code> in Railway instead.",
            parse_mode=ParseMode.HTML,
        )
        return
    if int(getattr(document, "file_size", 0) or 0) > 2 * 1024 * 1024:
        await message.reply_text("❌ Cookie files larger than 2 MB are rejected.")
        return

    status = await message.reply_text("⏳ Validating and saving the cookie file...")
    temp_name = None
    try:
        temp_dir = Path(tempfile.mkdtemp(prefix="waguri-youtube-cookies-", dir="/tmp"))
        temp_path = temp_dir / "incoming_cookies.txt"
        temp_name = temp_dir
        downloaded = await client.download_media(source, file_name=str(temp_path))
        if not downloaded or not Path(downloaded).is_file():
            raise RuntimeError("Telegram did not return the cookie file.")
        raw = Path(downloaded).read_bytes()
        if not _is_netscape_cookie_text(raw):
            raise ValueError("Invalid format. Export cookies as Netscape cookies.txt, not JSON or HTML.")
        _atomic_cookie_write(raw)
        # In-process uploaded cookies supersede the environment value for this run.
        os.environ.pop("YT_COOKIES_B64", None)
        await status.edit_text(
            "✅ YouTube cookies saved locally.\n"
            "The cookie file is stored with mode 600. For persistence across Railway redeploys, mount a volume at DATA_DIR or set YT_COOKIES_B64 in Railway Variables."
        )
        logger.info("YouTube cookies updated through /setytcookies; cookie contents were not logged")
    except Exception as exc:  # noqa: BLE001
        logger.exception("Could not save YouTube cookies")
        await status.edit_text(f"❌ Could not save cookies: {str(exc)[:700]}")
    finally:
        if temp_name:
            shutil.rmtree(temp_name, ignore_errors=True)


@Client.on_message(filters.command("clearytcookies") & filters.user(OWNER_ID))
async def clear_youtube_cookies_command(client: Client, message: Message):
    os.environ.pop("YT_COOKIES_B64", None)
    removed = False
    try:
        if COOKIE_PATH.is_file():
            COOKIE_PATH.unlink()
            removed = True
    except OSError:
        logger.exception("Could not remove YouTube cookie file")
        await message.reply_text("❌ Could not remove the local cookie file. Check Railway volume permissions.")
        return
    await message.reply_text(
        ("✅ Local YouTube cookies removed." if removed else "No local YouTube cookie file was present.")
        + "\nTo disable environment-provided cookies after a restart, also remove YT_COOKIES_B64 from Railway Variables."
    )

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
    """Prefer yt-dlp's maintained client selection before legacy forced clients.

    Forcing mweb first can spend a long time fetching a player script/attestation
    before yt-dlp gets a chance to try its current default client set. The default
    set is updated alongside YouTube changes and is the safest first attempt.
    """
    attempts: list[tuple[str, Path | None, str]] = []
    if cookie_path:
        attempts.extend([
            ("tv", cookie_path, "tv + cookies (lightweight, no PO token required)"),
            ("android_vr", None, "android_vr without cookies (no PO token required)"),
            ("web_safari", cookie_path, "web_safari + cookies + PO token"),
            ("mweb", cookie_path, "mweb + cookies + PO token"),
            ("default", cookie_path, "default YouTube clients + cookies"),
        ])
    else:
        attempts.extend([
            ("android_vr", None, "android_vr without cookies (no PO token required)"),
            ("tv", None, "tv without cookies (lightweight)"),
            ("web_safari", None, "web_safari without cookies + PO token"),
            ("mweb", None, "mweb without cookies + PO token"),
            ("default", None, "default YouTube clients"),
        ])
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
        "--socket-timeout", str(min(DOWNLOAD_TIMEOUT, 10)),
        "--retries", "1",
        "--fragment-retries", "2",
        "--extractor-retries", "1",
        "--file-access-retries", "2",
        "--concurrent-fragments", os.environ.get("YT_CONCURRENT_FRAGMENTS", "1"),
        "--no-cache-dir",
        "--http-chunk-size", "10M",
        "--extractor-args", f"youtube:player_client={player_client}",
        "-f", _format_selector(quality),
        "-o", str(attempt_dir / "%(title).100s [%(id)s].%(ext)s"),
    ]
    use_node = os.environ.get("YT_USE_NODE", "1").strip().lower() in {"1", "true", "yes"}
    if use_node and shutil.which("node") and player_client in {"default", "tv", "web", "web_safari", "mweb"}:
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
    client_timeout = max(15, int(os.environ.get("YT_CLIENT_TIMEOUT", "35") or 35))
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
        last_activity = [time.monotonic()]
        stall_timeout = max(25, int(os.environ.get("YT_STALL_TIMEOUT", "45") or 45))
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
                    lower = line.lower()
                    clean = re.sub(r"\s+", " ", line).strip()

                    if "[download]" in line and "%" in line:
                        started_dl.set()
                        last_activity[0] = time.monotonic()
                        detail = re.sub(r"\s+", " ", line.replace("[download]", "")).strip()[:80]
                        progress_state["text"] = (
                            f"Downloading with {player_client} ({index}/{len(attempts)}) — {detail}"
                        )
                    elif "[Merger]" in line or "[ExtractAudio]" in line:
                        started_dl.set()
                        last_activity[0] = time.monotonic()
                        progress_state["text"] = f"Processing downloaded media with {player_client}..."
                    elif "generating a" in lower and "po token" in lower:
                        progress_state["text"] = "Requesting a YouTube PO token from the local provider..."
                    elif "sign in to confirm" in lower or "not a bot" in lower:
                        progress_state["text"] = "YouTube returned a bot-verification challenge; checking fallback clients..."
                    elif "po token" in lower or "[pot:" in lower or "bgutil" in lower:
                        progress_state["text"] = f"PO-token step ({player_client}): {clean[:76]}"
                    elif any(marker in lower for marker in (
                        "downloading webpage", "downloading player", "player api",
                        "player response", "extracting url", "downloading tv client",
                        "downloading mweb client", "downloading ios player",
                    )):
                        progress_state["text"] = f"YouTube extraction ({player_client}): {clean[:76]}"
                    elif "error:" in lower or "warning:" in lower:
                        progress_state["text"] = f"{player_client} response: {clean[:76]}"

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
                if started_dl.is_set() and (now - last_activity[0]) > stall_timeout:
                    _kill_process_tree(proc)
                    raise TimeoutError(f"Client {player_client} stalled with no progress for {stall_timeout}s")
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
    if is_youtube_playlist_url(url):
        await _run_ytpl_job(client, message, actor_id, url, quality or '720p', '')
        return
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
    await message.reply_text(_status_command_help(), parse_mode=ParseMode.HTML)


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


MAX_YT_PLAYLIST = int(os.environ.get("MAX_YT_PLAYLIST", 100))


def is_youtube_playlist_url(url: str) -> bool:
    """Return True for dedicated YouTube playlist URLs (or list= without a single v= video)."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    path = (parsed.path or "").lower()
    qs = parsed.query or ""
    has_list = bool(re.search(r"(?:^|&)list=[^&]+", qs))
    has_video = bool(re.search(r"(?:^|&)v=[^&]+", qs))
    return has_list and (path.startswith("/playlist") or not has_video)


def parse_playlist_range(spec: str, total: int) -> tuple[int, int]:
    """Parse 1-based playlist range like '', '1-10', '5-', '-8', or '3'."""
    if total <= 0:
        raise ValueError("Playlist contains no accessible videos.")
    raw = (spec or "").strip()
    if not raw:
        return 1, total
    m = re.fullmatch(r"(\d+)?\s*-\s*(\d+)?", raw)
    if m:
        s_str, e_str = m.groups()
        if not s_str and not e_str:
            raise ValueError("Range must look like 1-10, 5-, -8, or 3.")
        start = int(s_str) if s_str else 1
        end = int(e_str) if e_str else total
    elif re.fullmatch(r"\d+", raw):
        start = end = int(raw)
    else:
        raise ValueError("Range must look like 1-10, 5-, -8, or 3.")
    start = max(1, start)
    end = min(total, end)
    if start > end:
        raise ValueError(f"Invalid range {raw!r} for a playlist with {total} video(s).")
    return start, end


def build_youtube_caption(info: dict, index: int | None = None, total: int | None = None) -> str:
    """Format a Telegram caption from YouTube's own title, channel, description & link."""
    title = str(info.get("title") or "YouTube video").strip()
    uploader = str(info.get("uploader") or info.get("channel") or "").strip()
    desc = str(info.get("description") or "").strip()
    webpage_url = str(info.get("webpage_url") or info.get("original_url") or "").strip()

    header = f"[{index}/{total}] {title}" if (index is not None and total is not None) else title
    lines = [header]
    if uploader:
        lines.append(f"Channel: {uploader}")
    if desc:
        compact_desc = re.sub(r"\n{3,}", "\n\n", desc).strip()
        if len(compact_desc) > 550:
            compact_desc = compact_desc[:547].rstrip() + "..."
        lines.extend(["", compact_desc])
    if webpage_url:
        lines.extend(["", webpage_url])
    return "\n".join(lines)[:1024]


def _parse_playlist_args(message: Message) -> tuple[str, str, str]:
    command = getattr(message, "command", None) or []
    args = [str(item).strip() for item in command[1:] if str(item).strip()]
    if not args:
        args = (message.text or "").split()[1:]
    if not args:
        raise ValueError(
            "Usage: <code>/ytpl PLAYLIST_URL [best|1080p|720p|480p|360p|audio] [start-end]</code>\n"
            "Example: <code>/ytpl https://youtube.com/playlist?list=... 720p 1-15</code>"
        )
    url = _validate_youtube_url(args[0])
    allowed_q = {"best", "2160p", "1440p", "1080p", "720p", "480p", "360p", "audio"}
    quality = "720p"
    range_spec = ""
    for token in args[1:]:
        low = token.lower()
        if low in allowed_q:
            quality = low
        elif re.fullmatch(r"\d*-\d*|\d+", token):
            range_spec = token
        else:
            raise ValueError(
                f"Unknown option <code>{html.escape(token)}</code>. "
                "Use a quality (best/1080p/720p/480p/360p/audio) and/or a range like 1-10."
            )
    return url, quality, range_spec


def _extract_playlist_entries_sync(
    url: str,
    cookie_path: Path | None,
    cancel_event: asyncio.Event | None = None,
) -> tuple[str, list[dict]]:
    """Fetch playlist metadata in a killable yt-dlp subprocess (--flat-playlist)."""
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--flat-playlist",
        "--dump-single-json",
        "--no-warnings",
        "--force-ipv4",
    ]
    tmp_cookie: Path | None = None
    if cookie_path and cookie_path.is_file():
        tmp_cookie = Path(tempfile.mkstemp(prefix="ytpl-ck-", suffix=".txt")[1])
        shutil.copy2(cookie_path, tmp_cookie)
        cmd.extend(["--cookies", str(tmp_cookie)])
    cmd.append(url)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + 60.0
    try:
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                _kill_process_tree(proc)
                raise YouTubeDownloadFailed("Playlist scan cancelled by user.")
            if time.monotonic() > deadline:
                _kill_process_tree(proc)
                raise YouTubeDownloadFailed("Playlist scan timed out after 60s.")
            time.sleep(0.25)
        stdout, stderr = proc.communicate(timeout=5)
        if proc.returncode != 0:
            raise YouTubeDownloadFailed(
                f"Could not read playlist: {(stderr or stdout or 'yt-dlp failed')[:400]}"
            )
        payload = json.loads(stdout or "{}")
    finally:
        if tmp_cookie:
            try:
                tmp_cookie.unlink(missing_ok=True)
            except OSError:
                pass

    pl_title = str(payload.get("title") or "YouTube Playlist").strip()
    raw_entries = payload.get("entries") or []
    entries: list[dict] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        vid_id = str(item.get("id") or "").strip()
        raw_url = str(item.get("url") or "").strip()
        if raw_url.startswith("http"):
            entry_url = raw_url
        elif vid_id:
            entry_url = f"https://www.youtube.com/watch?v={vid_id}"
        else:
            continue
        entries.append({
            "id": vid_id,
            "title": str(item.get("title") or vid_id or "Untitled").strip(),
            "url": entry_url,
        })
    return pl_title, entries


async def _run_ytpl_job(
    client: Client,
    message: Message,
    actor_id: int,
    url: str,
    quality: str,
    range_spec: str,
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
    await status_box.update("🔎 Scanning YouTube playlist entries...", force=True)

    uploaded = 0
    failed: list[str] = []
    consecutive_bot_blocks = 0
    try:
        cookie_path = _cookie_file_from_environment()
        async with _DOWNLOAD_LOCK:
            pl_title, entries = await asyncio.to_thread(
                _extract_playlist_entries_sync, url, cookie_path, cancel_ev
            )
            total_in_pl = len(entries)
            start_idx, end_idx = parse_playlist_range(range_spec, total_in_pl)
            selected = entries[start_idx - 1 : end_idx]
            if len(selected) > MAX_YT_PLAYLIST:
                raise ValueError(
                    f"Selected range has {len(selected)} videos; max per /ytpl run is {MAX_YT_PLAYLIST} "
                    f"(use a range like 1-{MAX_YT_PLAYLIST} or raise MAX_YT_PLAYLIST)."
                )

            await status_box.update(
                f"📃 Playlist: {pl_title[:80]}\n"
                f"Found {total_in_pl} video(s) • Downloading #{start_idx}–#{end_idx} ({len(selected)} total) in {quality}...",
                force=True,
            )

            for pos, entry in enumerate(selected, start=start_idx):
                if cancel_ev.is_set():
                    await status_box.update(
                        f"🛑 Playlist stopped by user after {uploaded} uploaded, {len(failed)} failed.",
                        force=True,
                    )
                    return

                item_root = Path(tempfile.mkdtemp(prefix="waguri-ytpl-", dir="/tmp"))
                progress_state = {"text": f"[{pos}/{end_idx}] Starting {entry['title'][:40]}..."}
                item_started = time.monotonic()
                try:
                    await status_box.update(
                        f"⏬ [{pos}/{end_idx}] Downloading: {entry['title'][:60]}", force=True
                    )
                    dl_task = asyncio.create_task(
                        asyncio.to_thread(
                            _download_sync,
                            entry["url"],
                            quality,
                            item_root,
                            cookie_path,
                            progress_state,
                            cancel_ev,
                        )
                    )
                    last_line = ""
                    while not dl_task.done():
                        await asyncio.sleep(3)
                        latest = progress_state.get("text", "")
                        if latest:
                            elapsed = int(time.monotonic() - item_started)
                            line = f"⏬ [{pos}/{end_idx}] {latest} • {elapsed}s"
                            if line != last_line or (elapsed % 9 == 0):
                                last_line = line
                                await status_box.update(line)
                    downloaded, info = await dl_task

                    title = str(info.get("title") or entry["title"] or downloaded.stem)
                    info.setdefault("webpage_url", entry["url"])
                    caption = build_youtube_caption(info, index=pos, total=total_in_pl)
                    thumb_path = _prepare_yt_thumbnail(downloaded, downloaded.parent)

                    async def on_upload_stage(text: str, _pos: int = pos, _end: int = end_idx):
                        await status_box.update(f"[{_pos}/{_end}] {text}")

                    progress = _progress_cb(on_upload_stage, f"⬆️ Uploading {title[:36]}")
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

                    uploaded += 1
                    consecutive_bot_blocks = 0
                except Exception as item_exc:  # noqa: BLE001
                    if cancel_ev.is_set():
                        await status_box.update(
                            f"🛑 Playlist stopped by user after {uploaded} uploaded, {len(failed)} failed.",
                            force=True,
                        )
                        return
                    logger.warning("Playlist item #%s failed (%s): %s", pos, entry["url"], item_exc)
                    failed.append(f"#{pos} {entry['title'][:40]}")
                    failure_detail = re.sub(r"\s+", " ", str(item_exc)).strip()[:220]
                    await status_box.update(
                        f"⚠️ [{pos}/{end_idx}] Could not download: {entry['title'][:48]}\n"
                        f"{failure_detail or 'Unknown yt-dlp error'}",
                        force=True,
                    )
                    if "bot-verification" in str(item_exc).lower() or "not a bot" in str(item_exc).lower():
                        consecutive_bot_blocks += 1
                        if consecutive_bot_blocks >= 2:
                            status_box.markup_fn = None
                            await status_box.update(
                                "⚠️ Stopped playlist early after 2 consecutive YouTube bot-verification blocks.\n"
                                "Set YT_COOKIES_B64 in Render Environment (so cookies survive restarts) and retry.",
                                force=True,
                            )
                            return
                    else:
                        consecutive_bot_blocks = 0
                finally:
                    shutil.rmtree(item_root, ignore_errors=True)

        status_box.markup_fn = None
        summary = (
            f"✅ Playlist complete: {pl_title[:80]}\n"
            f"Uploaded: {uploaded}/{len(selected)} • Failed: {len(failed)}"
        )
        if failed:
            summary += "\nSkipped: " + ", ".join(failed[:10])
            if len(failed) > 10:
                summary += f" (+{len(failed) - 10} more)"
        await status_box.update(summary, force=True)
    except Exception as exc:  # noqa: BLE001
        status_box.markup_fn = None
        logger.exception("/ytpl command failed")
        await status_box.update(f"❌ YouTube playlist failed: {str(exc)[:700]}", force=True)
    finally:
        _YTDL_CANCEL_EVENTS.pop(actor_id, None)


@Client.on_message(filters.command(["ytpl", "playlist"]) & authorized_filter())
async def youtube_playlist_command(client: Client, message: Message):
    if yt_dlp is None:
        await message.reply_text("❌ yt-dlp is missing. Rebuild the image after updating requirements.txt.")
        return
    try:
        url, quality, range_spec = _parse_playlist_args(message)
    except ValueError as exc:
        await message.reply_text(str(exc), parse_mode=ParseMode.HTML)
        return
    actor_id = get_actor_id(message)
    await _run_ytpl_job(client, message, actor_id, url, quality, range_spec)

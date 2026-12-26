print("BOOTING APP...", flush=True)

import asyncio
import inspect
import json
import logging
import os
import signal
import sys
from threading import Thread

import uvicorn
from pyrogram import Client, idle
from pyrogram.errors import FloodWait
from pyrogram.types import BotCommand

from app.web import create_web_app
from config import API_HASH, API_ID, BOT_TOKEN, LOG_FORMAT, OWNER_ID, SESSION_STRING
from plugins.helpers import RingBufferHandler
from storage import init_storage

BOT_STATE = "starting"


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({
            "ts": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        })


def _configure_logging() -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    stream = logging.StreamHandler(sys.stdout)
    ring = RingBufferHandler()
    fmt = _JsonFormatter() if LOG_FORMAT == "json" else logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    stream.setFormatter(fmt)
    ring.setFormatter(fmt)
    root.handlers = [stream, ring]
    logging.getLogger("pyrogram").setLevel(logging.WARNING)


_configure_logging()
logger = logging.getLogger("main")

web_app = create_web_app(lambda: BOT_STATE)


def run_web_server() -> None:
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(web_app, host="0.0.0.0", port=port, log_level="warning")


def check_config():
    missing = [
        name
        for name, value in {
            "API_ID": API_ID,
            "API_HASH": API_HASH,
            "BOT_TOKEN": BOT_TOKEN,
            "SESSION_STRING": SESSION_STRING,
            "OWNER_ID": OWNER_ID,
        }.items()
        if not value
    ]
    if missing:
        logger.error("Missing environment variables: %s", ", ".join(missing))
        sys.exit(1)


def create_clients():
    session_dir = os.environ.get("SESSION_DIR") or os.environ.get("DATA_DIR", "data")
    os.makedirs(session_dir, exist_ok=True)

    def _client_perf_kwargs() -> dict:
        desired = {
            "max_concurrent_transmissions": int(os.environ.get("MAX_CONCURRENT_TRANSMISSIONS", 2) or 2),
            "workers": int(os.environ.get("CLIENT_WORKERS", 4) or 4),
            "sleep_threshold": 30,
        }
        try:
            params = inspect.signature(Client.__init__).parameters
            return {k: v for k, v in desired.items() if k in params}
        except (TypeError, ValueError):
            return {}

    perf = _client_perf_kwargs()
    bot = Client(
        "SaveBot",
        api_id=API_ID,
        api_hash=API_HASH,
        bot_token=BOT_TOKEN,
        plugins=dict(root="plugins"),
        workdir=session_dir,
        **perf,
    )
    user_options = dict(perf)
    try:
        if "no_updates" in inspect.signature(Client.__init__).parameters:
            user_options["no_updates"] = True
            logger.info("SaveUser: no_updates=True (update delivery disabled)")
    except (TypeError, ValueError):
        pass

    userbot = Client(
        "SaveUser",
        api_id=API_ID,
        api_hash=API_HASH,
        session_string=SESSION_STRING,
        in_memory=True,
        **user_options,
    )

    bot.userbot = userbot
    bot.poster = bot
    return bot, userbot


async def register_bot_commands(bot):
    commands = [
        BotCommand("start", "Open Waguri dashboard"),
        BotCommand("menu", "Open the control panel"),
        BotCommand("help", "Show all commands and examples"),
        BotCommand("save", "Save one Telegram post"),
        BotCommand("rename", "Upload one post with a new filename"),
        BotCommand("batch", "Upload one message range"),
        BotCommand("multibatch", "Upload multiple titled ranges"),
        BotCommand("upload", "Upload the replied-to message"),
        BotCommand("settarget", "Set the destination group"),
        BotCommand("target", "Show the saved destination"),
        BotCommand("cleartarget", "Clear the destination group"),
        BotCommand("settings", "Show transfer preferences"),
        BotCommand("setcaption", "Set append or replacement caption"),
        BotCommand("clearcaption", "Clear custom caption"),
        BotCommand("setthumb", "Set a custom thumbnail by replying to an image"),
        BotCommand("clearthumb", "Clear custom thumbnail"),
        BotCommand("setthumbmode", "Choose source, custom or no thumbnail"),
        BotCommand("replaceword", "Add filename and caption replacement rule"),
        BotCommand("clearreplace", "Clear all replacement rules"),
        BotCommand("setpin", "Enable or disable auto-pin"),
        BotCommand("stats", "Show transfer and safety status"),
        BotCommand("pause", "Pause the active batch"),
        BotCommand("resume", "Resume a paused or interrupted batch"),
        BotCommand("queue", "View queued batch jobs"),
        BotCommand("clearqueue", "Clear queued batch jobs"),
        BotCommand("setfilter", "Filter media types for batches"),
        BotCommand("resetguard", "Reset the FloodWait safety circuit"),
        BotCommand("cancel", "Cancel the active batch"),
        BotCommand("ytdl", "Download a YouTube video or Short"),
        BotCommand("ytpl", "Download a YouTube playlist in sequence"),
        BotCommand("ytstatus", "Check YouTube downloader readiness"),
        BotCommand("setytcookies", "Save a YouTube cookies.txt file"),
        BotCommand("clearytcookies", "Remove saved YouTube cookies"),
        BotCommand("igdl", "Download an Instagram Reel, Video or Post"),
        BotCommand("igstatus", "Check Instagram downloader readiness"),
        BotCommand("setigcookies", "Save an Instagram cookies.txt file"),
        BotCommand("clearigcookies", "Remove saved Instagram cookies"),
        BotCommand("pindl", "Download a Pinterest video or picture"),
        BotCommand("pinstatus", "Check Pinterest downloader readiness"),
        BotCommand("epub2pdf", "Convert an EPUB book to PDF"),
        BotCommand("pdf2img", "Convert PDF pages or extract images"),
        BotCommand("redditdl", "Download a Reddit video, photo or gallery"),
        BotCommand("redditstatus", "Check Reddit downloader readiness"),
        BotCommand("terabox", "Download files/videos from a TeraBox link"),
        BotCommand("teraboxstatus", "Check TeraBox downloader readiness"),
        BotCommand("ocr", "Make any image or scanned PDF selectable"),
        BotCommand("ocrstatus", "Check OCR engine readiness"),
        BotCommand("xdl", "Download X/Twitter videos, GIFs & photos"),
        BotCommand("music", "Download MP3 audio from link or song query"),
        BotCommand("gdl", "Download a file from Google Drive"),
        BotCommand("dl", "Download a direct HTTP/HTTPS file link"),
        BotCommand("broadcast", "Send or copy an announcement to all chats"),
        BotCommand("fwbroadcast", "Forward a replied message to all chats"),
        BotCommand("bctargets", "List registered broadcast chats"),
        BotCommand("addbc", "Add a group/channel ID for broadcasts"),
        BotCommand("delbc", "Remove a chat ID from broadcasts"),
        BotCommand("compress", "Compress a replied video with ffmpeg"),
        BotCommand("split", "Split a large replied file into parts"),
        BotCommand("toaudio", "Extract MP3 audio from a replied video"),
        BotCommand("trim", "Trim a replied video/audio by timestamps"),
        BotCommand("sub", "Extract or convert subtitles to plain text"),
        BotCommand("mergepdf", "Merge multiple replied PDFs into one"),
        BotCommand("splitpdf", "Extract a page range from a PDF"),
        BotCommand("watermark", "Stamp a text watermark onto a PDF"),
        BotCommand("pdf2epub", "Convert a PDF into a clean EPUB3 ebook"),
        BotCommand("autodetect", "Toggle auto-detecting pasted links in DM"),
        BotCommand("setname", "Set a global filename template"),
        BotCommand("clearname", "Clear the global filename template"),
        BotCommand("mirror", "Manage auto-mirror channel rules"),
        BotCommand("retry", "Retry previously failed links"),
        BotCommand("plugins", "Open the full plugins & tools hub"),
        BotCommand("logs", "Download recent bot logs (owner)"),
        BotCommand("allowuser", "Authorize an extra user (owner)"),
        BotCommand("revokeuser", "Revoke an extra user (owner)"),
    ]
    try:
        await bot.set_bot_commands(commands)
        logger.info("Registered %s Bot menu commands", len(commands))
    except Exception:
        logger.exception("Could not register Bot menu commands")


async def stop_client(client, name):
    try:
        if client.is_connected:
            await client.stop()
    except Exception as exc:  # noqa: BLE001
        logger.warning("Error while stopping %s client: %s", name, exc)


def _signal_active_batches_to_pause() -> None:
    try:
        from plugins.save import active_jobs

        for ev in list(active_jobs.values()):
            ev.set()
    except Exception:
        pass


async def main():
    global BOT_STATE

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _signal_active_batches_to_pause)
        except NotImplementedError:
            pass

    while True:
        bot, userbot = create_clients()
        flood_wait_seconds = None
        try:
            BOT_STATE = "starting_user_client"
            logger.info("Starting User Client...")
            await asyncio.wait_for(userbot.start(), timeout=90)
            me = await userbot.get_me()
            logger.info("User Client started as %s (id=%s)", me.first_name, me.id)

            BOT_STATE = "starting_bot_client"
            logger.info("Starting Bot Client...")
            await asyncio.wait_for(bot.start(), timeout=90)
            bme = await bot.get_me()
            logger.info("Bot Client started as @%s", bme.username)
            await register_bot_commands(bot)

            BOT_STATE = "running"
            logger.info("Both clients started successfully. Bot is running!")
            await idle()
            break

        except FloodWait as exc:
            flood_wait_seconds = max(1, int(getattr(exc, "value", 1)))
            BOT_STATE = "waiting_for_floodwait"
            logger.error("Telegram rate-limited client startup. Required wait: %s seconds.", flood_wait_seconds)

        finally:
            if flood_wait_seconds is None:
                BOT_STATE = "stopping"
            _signal_active_batches_to_pause()
            await stop_client(bot, "bot")
            await stop_client(userbot, "user")

        if flood_wait_seconds is None:
            break

        wait_seconds = flood_wait_seconds + 10
        logger.warning("Waiting %s seconds before one controlled startup retry...", wait_seconds)
        await asyncio.sleep(wait_seconds)


if __name__ == "__main__":
    check_config()
    init_storage()
    print("STARTING THREADS...", flush=True)
    Thread(target=run_web_server, daemon=True).start()
    try:
        asyncio.run(main())
    except Exception:
        logger.exception("Fatal error in main()")
        sys.exit(1)

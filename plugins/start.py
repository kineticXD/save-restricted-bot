import logging
from html import escape

from pyrogram import Client, filters, enums
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, Message

from plugins.helpers import authorized_filter, get_actor_id
from storage import get_target

logger = logging.getLogger(__name__)


def dashboard_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("💾 Save one post", callback_data="menu:save"),
                InlineKeyboardButton("📚 Batch upload", callback_data="menu:batch"),
            ],
            [InlineKeyboardButton("🧩 Multi-batch sections", callback_data="menu:multibatch")],
            [InlineKeyboardButton("✏️ Rename a file", callback_data="menu:rename")],
            [InlineKeyboardButton("📤 Upload replied file", callback_data="menu:upload")],
            [
                InlineKeyboardButton("🎯 Set destination", callback_data="menu:settarget"),
                InlineKeyboardButton("📍 Current target", callback_data="menu:target"),
            ],
            [
                InlineKeyboardButton("⚙️ Transfer settings", callback_data="menu:settings"),
                InlineKeyboardButton("📊 Stats", callback_data="menu:stats"),
            ],
            [InlineKeyboardButton("❔ Help", callback_data="menu:help")],
            [InlineKeyboardButton("🛑 Cancel batch", callback_data="menu:cancel")],
        ]
    )


def dashboard_text(owner_id: int):
    target = get_target(owner_id)
    if target:
        target_text = f"<b>Destination:</b> {escape(str(target['target_title']))} (<code>{target['target_chat_id']}</code>)"
        if target.get("target_thread_id"):
            target_text += f"\n<b>Topic ID:</b> <code>{target['target_thread_id']}</code>"
    else:
        target_text = "<b>Destination:</b> Not configured yet"
    return (
        "✨ <b>WAGURI — CONTROL CENTER</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Choose an action below. The bot account posts to the destination; "
        "your signed-in session reads source links.\n\n"
        f"{target_text}\n\n"
        "<i>Admin rights are not required when the group allows regular members "
        "to send messages and media.</i>\n\n"
        "<b>New tools:</b> titled multi-batches, custom filenames, captions, "
        "thumbnails, word replacement and auto-pin. Use /settings to configure them."
    )


@Client.on_message(filters.command(["start", "menu"]) & authorized_filter())
async def start_handler(client: Client, message: Message):
    logger.info("Dashboard opened by owner id=%s", message.from_user.id)
    await message.reply_text(
        dashboard_text(get_actor_id(message)),
        reply_markup=dashboard_keyboard(),
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("help") & authorized_filter())
async def help_handler(client: Client, message: Message):
    text = (
        "<b>WAGURI COMMANDS</b>\n\n"
        "<code>/save LINK</code> — save one post\n"
        '<code>/save LINK --name "Lecture 01.mp4"</code> — rename a file\n'
        '<code>/save LINK --caption "My caption"</code> — custom one-off caption\n'
        '<code>/rename LINK "New name.mp4"</code> — upload with a new filename\n'
        "<code>/batch START END --title &quot;Section title&quot;</code> — one titled range\n"
        "<code>/multibatch</code> — several titled ranges in order\n"
        "<code>/upload</code> — upload a replied-to message\n"
        "<code>/settarget</code>, <code>/target</code>, <code>/cleartarget</code> — destination\n"
        "<code>/settings</code> — view transfer settings\n"
        "<code>/setcaption append|replace TEXT</code> — default caption rule\n"
        "<code>/clearcaption</code> — clear default caption\n"
        "<code>/setthumb</code> — reply to a photo to set custom thumbnail\n"
        "<code>/clearthumb</code> — clear custom thumbnail\n"
        "<code>/setthumbmode source|custom|none</code> — choose thumbnail mode\n"
        '<code>/replaceword "old" =&gt; "new"</code> — text replacement\n'
        "<code>/clearreplace</code> — clear replacement rules\n"
        "<code>/setpin on|off</code> — auto-pin uploaded posts\n"
        "<code>/stats</code> — transfer status\n"
        "<code>/cancel</code> — cancel the active batch\n"
        "<code>/ytdl URL [720p|1080p|audio]</code> — download a YouTube video/Short\n"
        "<code>/ytpl URL [720p|1080p|audio] [1-20]</code> — download a YouTube playlist in order\n"
        "<code>/ytstatus</code> — check downloader, cookies and PO-token provider\n"
        "<code>/setytcookies</code> — reply to a Netscape cookies.txt file to save it\n"
        "<code>/clearytcookies</code> — remove locally saved YouTube cookies\n"
        "<code>/igdl URL [1080p|720p|audio]</code> — download Instagram Reels, Videos &amp; Posts\n"
        "<code>/igstatus</code> — check Instagram downloader &amp; cookies\n"
        "<code>/setigcookies</code> / <code>/clearigcookies</code> — manage Instagram cookies\n"
        "<code>/pindl URL</code> (or <code>/pin URL</code>) — download Pinterest videos &amp; pictures\n"
        "<code>/epub2pdf</code> — reply to an .epub file to convert it to PDF\n"
        "<code>/pdf2img [1-5|images|zip]</code> — reply to a .pdf to render pages or extract images\n"
        "<code>/redditdl URL</code> (or <code>/reddit URL</code>) — download Reddit videos, photos &amp; galleries\n"
        "<code>/terabox URL</code> (or <code>/tb URL</code>) — download TeraBox files &amp; videos\n"
        "<code>/ocr [pdf|text|1-10]</code> — reply to any image or PDF to make text selectable\n"
        "<code>/xdl URL</code> (or <code>/x</code>, <code>/twitter</code>) — download X/Twitter videos, GIFs &amp; photos\n"
        "<code>/music QUERY|URL</code> (or <code>/mp3</code>, <code>/song</code>) — download MP3 audio\n"
        "<code>/gdl URL</code> / <code>/dl URL</code> — Google Drive &amp; direct HTTP downloads\n"
        "<code>/compress</code>, <code>/split</code>, <code>/toaudio</code>, <code>/trim</code>, <code>/sub</code> — media tools\n"
        "<code>/mergepdf</code>, <code>/splitpdf</code>, <code>/watermark</code>, <code>/pdf2epub</code> — PDF tools\n"
        "<code>/autodetect on|off</code>, <code>/mirror</code>, <code>/retry</code>, <code>/setname</code>, <code>/plugins</code> — automation &amp; hub\n\n"
        "Use double quotes around titles or filenames that contain spaces."
    )
    await message.reply_text(text, parse_mode=enums.ParseMode.HTML)

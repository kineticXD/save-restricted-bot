import html
import logging

from pyrogram import Client, enums, filters
from pyrogram.types import Message

from plugins.helpers import authorized_filter, get_actor_id, get_destination, prepare_chats
from plugins.save import StatusBox, get_poster
from plugins.transfer import UnsupportedMedia, copy_or_reupload
from storage import get_preferences

logger = logging.getLogger(__name__)


@Client.on_message(filters.command("upload") & authorized_filter())
async def upload_replied_message(client: Client, message: Message):
    actor_id = get_actor_id(message)
    source_msg = getattr(message, "reply_to_message", None)
    if source_msg is None:
        await message.reply_text(
            "Reply to a photo, video, document, audio or text message with <code>/upload</code>.",
            parse_mode=enums.ParseMode.HTML,
        )
        return

    try:
        target_chat, thread_id = await get_destination(message, actor_id, client=client)
    except LookupError as exc:
        await message.reply_text(f"🎯 {exc}")
        return

    source_chat = source_msg.chat.id
    poster = get_poster(client)
    status_box = StatusBox(None, message.reply_text, owner_key=actor_id)
    await status_box.update("⏳ Uploading your replied message...", force=True)

    async def on_stage(text: str):
        await status_box.update(text)

    try:
        problem = await prepare_chats(poster, source_chat, target_chat, sender=poster)
        if problem:
            await status_box.update(f"❌ {problem}", force=True)
            return
        await copy_or_reupload(
            poster,
            source_chat,
            source_msg,
            target_chat,
            thread_id=thread_id,
            on_stage=on_stage,
            sender=poster,
            preferences=get_preferences(actor_id),
        )
        await status_box.update("✅ Message uploaded to the destination group.", force=True)
    except UnsupportedMedia as exc:
        await status_box.update(f"⚠️ Skipped: {exc}", force=True)
    except Exception as exc:  # noqa: BLE001
        logger.exception("/upload failed")
        name = type(exc).__name__
        if name in {"ChatWriteForbidden", "ChatAdminRequired", "ChatRestricted"}:
            reason = (
                "The bot cannot post there. Allow regular members to send messages and media; "
                "admin-only groups cannot be bypassed."
            )
        elif name in {"UserNotParticipant", "PeerIdInvalid", "ChannelPrivate"}:
            reason = "Add the bot to the destination group as a regular member, then try again."
        else:
            reason = str(exc)
        await status_box.update(f"❌ Upload failed: {html.unescape(reason)}", force=True)

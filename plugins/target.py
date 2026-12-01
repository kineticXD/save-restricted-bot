"""Destination-group commands with dynamic bot username and multi-user isolation."""
from __future__ import annotations

import logging
import re
from typing import Any

from pyrogram import Client, filters
from pyrogram.types import Message

from plugins.helpers import authorized_filter, get_actor_id
from storage import clear_target, get_target, set_target

logger = logging.getLogger(__name__)


def _normalized_chat_kind(chat: Any) -> str:
    value = getattr(chat, "type", None)
    for candidate in (getattr(value, "value", None), getattr(value, "name", None), value):
        if candidate is None:
            continue
        text = re.sub(r"[^a-z]", "", str(candidate).strip().lower().rsplit(".", 1)[-1])
        if "supergroup" in text:
            return "supergroup"
        if "channel" in text:
            return "channel"
        if text == "group" or text.endswith("group"):
            return "group"
        if "private" in text:
            return "private"
        if text == "bot" or text.endswith("bot"):
            return "bot"
    return "unknown"


def _is_group_or_supergroup(chat: Any) -> bool:
    if chat is None:
        return False
    kind = _normalized_chat_kind(chat)
    if kind in {"group", "supergroup"}:
        return True
    if kind in {"channel", "private", "bot"}:
        return False
    try:
        return int(getattr(chat, "id", 0) or 0) < 0
    except (TypeError, ValueError):
        return False


def _command_args(message: Message) -> list[str]:
    command = getattr(message, "command", None) or []
    if not isinstance(command, (list, tuple)):
        return []
    return [str(item).strip() for item in command[1:] if str(item).strip()]


async def _own_bot_username(client: Client) -> str | None:
    me = getattr(client, "me", None)
    username = getattr(me, "username", None) if me else None
    if not username:
        try:
            me = await client.get_me()
            username = getattr(me, "username", None)
        except Exception:
            logger.exception("Could not read bot username")
    return str(username).lstrip("@") if username else None


@Client.on_message(filters.command("settarget") & authorized_filter())
async def set_target_handler(client: Client, message: Message):
    actor_id = get_actor_id(message)
    args = _command_args(message)
    current_chat = getattr(message, "chat", None)
    current_is_group = _is_group_or_supergroup(current_chat)
    own_username = await _own_bot_username(client)
    bot_cmd = f"/settarget@{own_username}" if own_username else "/settarget"

    if current_is_group and args and own_username:
        if args[0].lstrip("@").casefold() == own_username.casefold():
            args = args[1:]

    if current_is_group and not args:
        chat = current_chat
        thread_id = getattr(message, "message_thread_id", None)
        if thread_id == 1:
            thread_id = None
    elif args:
        identifier: int | str = args[0]
        if str(identifier).lstrip("-").isdigit():
            identifier = int(identifier)
        elif own_username and str(identifier).lstrip("@").casefold() == own_username.casefold():
            await message.reply_text(
                f"❌ That is this bot's username, not a group username.\n\n"
                f"Add this bot to the destination group and send {bot_cmd} inside that group."
            )
            return
        else:
            identifier = str(identifier).lstrip("@")
        try:
            chat = await client.get_chat(identifier)
        except Exception as exc:
            logger.warning("Could not resolve destination %r: %s", identifier, exc)
            await message.reply_text(
                f"❌ I couldn't open that destination.\n\n"
                f"For a private group, add this bot and run {bot_cmd} inside that group.\n"
                "For a public group, pass its @GroupUsername in private chat."
            )
            return
        thread_id = None
    else:
        await message.reply_text(
            "🎯 SET DESTINATION GROUP\n\n"
            "1. Add this bot to your destination group as a regular member.\n"
            "2. Open the group's General topic.\n"
            f"3. Send {bot_cmd} without an extra argument."
        )
        return

    if not _is_group_or_supergroup(chat):
        await message.reply_text(
            "❌ Telegram did not identify this destination as a group.\n\n"
            f"Detected chat ID: {getattr(chat, 'id', None)}\n"
            f"Detected chat type: {getattr(chat, 'type', None)!s}\n\n"
            f"Send {bot_cmd} directly inside the group."
        )
        return

    chat_id = int(chat.id)
    title = getattr(chat, "title", None) or getattr(chat, "first_name", None) or "Telegram group"
    username = getattr(chat, "username", None)
    set_target(actor_id, chat_id, thread_id, title, username)

    await message.reply_text(
        "✅ DESTINATION SAVED\n\n"
        f"Group: {title}\n"
        f"Chat ID: {chat_id}\n"
        + (f"Topic ID: {thread_id}\n" if thread_id else "")
        + "\nThe bot can post as a regular member when group permissions allow it."
    )


@Client.on_message(filters.command("target") & authorized_filter())
async def show_target_handler(client: Client, message: Message):
    actor_id = get_actor_id(message)
    target = get_target(actor_id)
    if not target:
        own_username = await _own_bot_username(client)
        bot_cmd = f"/settarget@{own_username}" if own_username else "/settarget"
        await message.reply_text(f"No destination is configured.\n\nAdd the bot to your group and send {bot_cmd} there.")
        return

    text = (
        "📍 SAVED DESTINATION\n\n"
        f"Group: {target.get('target_title') or 'Telegram group'}\n"
        f"Chat ID: {target['target_chat_id']}"
    )
    if target.get("target_username"):
        text += f"\nUsername: @{target['target_username']}"
    if target.get("target_thread_id"):
        text += f"\nTopic ID: {target['target_thread_id']}"
    await message.reply_text(text)


@Client.on_message(filters.command("cleartarget") & authorized_filter())
async def clear_target_handler(client: Client, message: Message):
    removed = clear_target(get_actor_id(message))
    await message.reply_text("✅ Destination removed." if removed else "There was no saved destination.")

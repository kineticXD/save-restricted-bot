"""Owner-only broadcast messenger for Waguri-San.

Commands (OWNER_ID only):
  /broadcast [-groups|-users] [-pin] [text]
      Send text or copy the replied message (photo/video/PDF/poll/text) to all
      registered broadcast targets.
  /fwbroadcast [-groups|-users] [-pin]
      Forward the replied message (preserving the original 'Forwarded from'
      header) to all registered broadcast targets.
  /bctargets
      List registered broadcast targets (DMs, groups, channels).
  /addbc <chat_id> [title]
      Manually register a group/channel/user chat ID for broadcasts.
  /delbc <chat_id>
      Remove a chat ID from broadcasts.

A lightweight non-blocking watcher auto-registers users and groups whenever
they message the bot, so you don't have to add everyone manually.
"""

from __future__ import annotations

import asyncio
import html
import logging

from pyrogram import Client, enums, filters
from pyrogram.errors import FloodWait
from pyrogram.types import Message

from config import OWNER_ID
from storage import (
    list_broadcast_targets,
    remove_broadcast_target,
    set_broadcast_target_enabled,
    upsert_broadcast_target,
)

logger = logging.getLogger(__name__)

BROADCAST_DELAY = 0.35
_PERMANENT_DROP_TOKENS = (
    "USER_IS_BLOCKED",
    "INPUT_USER_DEACTIVATED",
    "PEER_ID_INVALID",
    "CHANNEL_PRIVATE",
    "CHAT_WRITE_FORBIDDEN",
    "USER_NOT_PARTICIPANT",
    "CHAT_ADMIN_REQUIRED",
    "BOT_WAS_KICKED",
    "BOT_BLOCKED",
)


def _chat_type_str(chat) -> str:
    raw = getattr(chat, "type", "private")
    val = getattr(raw, "value", str(raw))
    return str(val).lower().split(".")[-1]


def _chat_title(chat) -> str:
    title = getattr(chat, "title", None)
    if title:
        return str(title)
    parts = [getattr(chat, "first_name", "") or "", getattr(chat, "last_name", "") or ""]
    name = " ".join(p for p in parts if p).strip()
    if name:
        return name
    username = getattr(chat, "username", None)
    return f"@{username}" if username else ""


def _parse_flags_and_text(raw_text: str) -> tuple[str, bool, str]:
    """Extract (-groups|-users), -pin flags and remaining text."""
    body = (raw_text or "").partition(" ")[2].strip()
    scope = "all"
    pin = False
    tokens = body.split()
    while tokens and tokens[0].startswith("-"):
        flag = tokens[0].lower()
        if flag in {"-groups", "-group", "-g"}:
            scope = "groups"
            tokens.pop(0)
        elif flag in {"-users", "-user", "-u", "-dm"}:
            scope = "users"
            tokens.pop(0)
        elif flag in {"-pin", "-p"}:
            pin = True
            tokens.pop(0)
        else:
            break
    # Rebuild remaining text preserving newlines after stripped flags.
    remaining = body
    if body:
        consumed = len(body.split()) - len(tokens)
        parts = body.split(None, consumed)
        remaining = parts[-1] if consumed and len(parts) > consumed else ("" if consumed else body)
    return scope, pin, remaining.strip()


def _is_permanent_delivery_error(exc: Exception) -> bool:
    name = type(exc).__name__.upper().replace("_", "")
    msg = str(exc).upper()
    return any(tok.replace("_", "") in name or tok in msg for tok in _PERMANENT_DROP_TOKENS)


async def _run_broadcast(
    client: Client,
    message: Message,
    *,
    forward_mode: bool,
) -> None:
    scope, pin, text = _parse_flags_and_text(message.text or "")
    replied = message.reply_to_message

    if forward_mode and not replied:
        await message.reply_text(
            "Reply to any message with <code>/fwbroadcast</code> to forward it.\n"
            "Flags: <code>-groups</code>, <code>-users</code>, <code>-pin</code>",
            parse_mode=enums.ParseMode.HTML,
        )
        return

    if not forward_mode and not replied and not text:
        await message.reply_text(
            "<b>Usage:</b>\n"
            "• <code>/broadcast Your announcement here</code>\n"
            "• Reply to any message/media/poll with <code>/broadcast</code> (copy)\n"
            "• Reply with <code>/fwbroadcast</code> (forward with tag)\n\n"
            "<b>Optional flags:</b> <code>-groups</code>, <code>-users</code>, <code>-pin</code>",
            parse_mode=enums.ParseMode.HTML,
        )
        return

    targets = list_broadcast_targets(only_enabled=True, scope=scope)
    if not targets:
        await message.reply_text(
            f"No broadcast targets found for scope <code>{scope}</code>.\n"
            "Add a group/channel with <code>/addbc &lt;chat_id&gt; [title]</code>.",
            parse_mode=enums.ParseMode.HTML,
        )
        return

    status = await message.reply_text(
        f"📣 Starting {'forward' if forward_mode else 'broadcast'} to <b>{len(targets)}</b> chat(s) "
        f"(scope: <code>{scope}</code>{', pin' if pin else ''})...",
        parse_mode=enums.ParseMode.HTML,
    )

    sent = 0
    pinned = 0
    failed = 0
    disabled = 0

    for target in targets:
        chat_id = int(target["chat_id"])
        delivered = None
        for attempt in range(3):
            try:
                if replied:
                    if forward_mode:
                        delivered = await client.forward_messages(
                            chat_id=chat_id,
                            from_chat_id=replied.chat.id,
                            message_ids=replied.id,
                        )
                    else:
                        delivered = await replied.copy(chat_id=chat_id)
                else:
                    delivered = await client.send_message(
                        chat_id=chat_id,
                        text=text,
                        disable_web_page_preview=False,
                    )
                break
            except FloodWait as fw:
                await asyncio.sleep(float(fw.value) + 1.0)
            except Exception as exc:  # noqa: BLE001
                if _is_permanent_delivery_error(exc):
                    set_broadcast_target_enabled(chat_id, False)
                    disabled += 1
                    logger.info("Disabled unreachable broadcast target %s: %s", chat_id, exc)
                else:
                    logger.warning("Broadcast failed for %s: %s", chat_id, exc)
                failed += 1
                delivered = None
                break

        if delivered is not None:
            sent += 1
            if pin and target.get("chat_type") in {"group", "supergroup", "channel"}:
                try:
                    msg_obj = delivered[0] if isinstance(delivered, list) else delivered
                    msg_id = getattr(msg_obj, "id", None)
                    if msg_id:
                        await client.pin_chat_message(
                            chat_id=chat_id,
                            message_id=msg_id,
                            disable_notification=True,
                        )
                        pinned += 1
                except Exception as pin_exc:  # noqa: BLE001
                    logger.debug("Could not pin broadcast in %s: %s", chat_id, pin_exc)

        await asyncio.sleep(BROADCAST_DELAY)

    summary = (
        f"✅ <b>Broadcast Complete</b>\n\n"
        f"• Scope: <code>{scope}</code>\n"
        f"• Sent: <b>{sent}</b> / {len(targets)}\n"
        f"• Pinned: <b>{pinned}</b>\n"
        f"• Failed: <b>{failed}</b>"
    )
    if disabled:
        summary += f" (auto-disabled {disabled} unreachable)"
    try:
        await status.edit_text(summary, parse_mode=enums.ParseMode.HTML)
    except Exception:
        await message.reply_text(summary, parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.incoming & ~filters.service, group=50)
async def _track_broadcast_target(client: Client, message: Message):
    try:
        chat = getattr(message, "chat", None)
        if chat and getattr(chat, "id", None):
            upsert_broadcast_target(int(chat.id), _chat_title(chat), _chat_type_str(chat))
    except Exception:
        pass
    message.continue_propagation()


@Client.on_message(filters.command("broadcast") & filters.user(OWNER_ID))
async def broadcast_command(client: Client, message: Message):
    await _run_broadcast(client, message, forward_mode=False)


@Client.on_message(filters.command("fwbroadcast") & filters.user(OWNER_ID))
async def fwbroadcast_command(client: Client, message: Message):
    await _run_broadcast(client, message, forward_mode=True)


@Client.on_message(filters.command("bctargets") & filters.user(OWNER_ID))
async def bctargets_command(client: Client, message: Message):
    rows = list_broadcast_targets(only_enabled=True, scope="all")
    if not rows:
        await message.reply_text(
            "No broadcast targets saved yet.\n"
            "Users and groups are added automatically when they message the bot, "
            "or use <code>/addbc &lt;chat_id&gt; [title]</code>.",
            parse_mode=enums.ParseMode.HTML,
        )
        return
    groups = [r for r in rows if r["chat_type"] in {"group", "supergroup", "channel"}]
    users = [r for r in rows if r["chat_type"] == "private"]
    lines = [f"<b>Broadcast Targets ({len(rows)} active)</b>"]
    if groups:
        lines.append(f"\n<b>Groups/Channels ({len(groups)}):</b>")
        for r in groups[:30]:
            t = html.escape(r["title"] or "Untitled")
            lines.append(f"• <code>{r['chat_id']}</code> — {t} ({r['chat_type']})")
    if users:
        lines.append(f"\n<b>Private Users ({len(users)}):</b>")
        for r in users[:20]:
            t = html.escape(r["title"] or "User")
            lines.append(f"• <code>{r['chat_id']}</code> — {t}")
        if len(users) > 20:
            lines.append(f"… and {len(users) - 20} more")
    await message.reply_text("\n".join(lines), parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("addbc") & filters.user(OWNER_ID))
async def addbc_command(client: Client, message: Message):
    args = (message.text or "").split(None, 2)
    if len(args) < 2:
        await message.reply_text(
            "Usage: <code>/addbc &lt;chat_id&gt; [title]</code>\n"
            "Example: <code>/addbc -1001234567890 Quiz Group</code>",
            parse_mode=enums.ParseMode.HTML,
        )
        return
    try:
        chat_id = int(args[1])
    except ValueError:
        await message.reply_text("❌ Chat ID must be an integer (e.g. <code>-1001234567890</code>).", parse_mode=enums.ParseMode.HTML)
        return
    title = args[2].strip() if len(args) > 2 else ""
    chat_type = "supergroup" if chat_id < 0 else "private"
    try:
        chat_obj = await client.get_chat(chat_id)
        if not title:
            title = _chat_title(chat_obj)
        chat_type = _chat_type_str(chat_obj)
    except Exception:
        pass
    upsert_broadcast_target(chat_id, title, chat_type)
    await message.reply_text(
        f"✅ Added broadcast target: <code>{chat_id}</code>"
        + (f" — {html.escape(title)}" if title else "")
        + f" ({chat_type})",
        parse_mode=enums.ParseMode.HTML,
    )


@Client.on_message(filters.command("delbc") & filters.user(OWNER_ID))
async def delbc_command(client: Client, message: Message):
    args = (message.text or "").split()
    if len(args) < 2:
        await message.reply_text("Usage: <code>/delbc &lt;chat_id&gt;</code>", parse_mode=enums.ParseMode.HTML)
        return
    try:
        chat_id = int(args[1])
    except ValueError:
        await message.reply_text("❌ Chat ID must be an integer.", parse_mode=enums.ParseMode.HTML)
        return
    removed = remove_broadcast_target(chat_id)
    if removed:
        await message.reply_text(f"🗑 Removed <code>{chat_id}</code> from broadcast targets.", parse_mode=enums.ParseMode.HTML)
    else:
        await message.reply_text(f"⚠️ Chat ID <code>{chat_id}</code> was not in broadcast targets.", parse_mode=enums.ParseMode.HTML)

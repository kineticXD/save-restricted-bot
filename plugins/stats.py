from datetime import timedelta

from pyrogram import Client, filters, enums
from pyrogram.types import Message

from config import OWNER_ID
import io
from plugins.helpers import authorized_filter, get_actor_id, get_recent_logs, guard
from plugins.save import active_jobs, pause_events
from plugins.transfer import _fmt_size
from storage import add_allowed_user, get_batch_checkpoint, get_target, get_transfer_stats, list_allowed_users, remove_allowed_user


@Client.on_message(filters.command("stats") & authorized_filter())
async def stats_handler(client: Client, message: Message):
    status = "🔴 PAUSED (Safety circuit open)" if guard.circuit_open else "🟢 READY"
    actor_id = get_actor_id(message)
    target = get_target(actor_id)
    target_label = target["target_title"] if target else "Not configured"
    reset = guard.flood_reset_time + timedelta(hours=24)

    owner_key = actor_id
    if owner_key in active_jobs:
        pe = pause_events.get(owner_key)
        batch_state = "Paused (use /resume)" if (pe and not pe.is_set()) else "Running"
    else:
        batch_state = "Idle"

    cp = get_batch_checkpoint(actor_id)
    cp_label = (
        f"{cp['status']} ({cp['success_count']}/{cp['total_count']}, last ID {cp['last_message_id']})"
        if cp else "None"
    )
    tstats = get_transfer_stats(actor_id)
    text = (
        "📊 **WAGURI BOT STATUS**\n\n"
        f"**Transfer state:** `{status}`\n"
        f"**Flood waits (24h):** `{guard.flood_count}`\n"
        f"**Next counter reset:** `{reset:%Y-%m-%d %H:%M}`\n"
        f"**Destination:** `{target_label}`\n"
        f"**Active batch:** `{batch_state}`\n"
        f"**Saved checkpoint:** `{cp_label}`\n\n"
        "📈 **LIFETIME METRICS**\n"
        f"**Files uploaded:** `{tstats['total_files']:,}`\n"
        f"**Data transferred:** `{_fmt_size(tstats['total_bytes'])}`\n"
        f"**Batches finished:** `{tstats['total_batches']:,}`\n"
        f"**Failed/skipped items:** `{tstats['failed_items']:,}`"
    )
    await message.reply_text(text, parse_mode=enums.ParseMode.MARKDOWN)


@Client.on_message(filters.command("resetguard") & filters.user(OWNER_ID))
async def reset_guard_handler(client: Client, message: Message):
    guard.reset()
    await message.reply_text("🟢 Safety circuit reset. Transfers are ready.")



@Client.on_message(filters.command("logs") & filters.user(OWNER_ID))
async def logs_handler(client: Client, message: Message):
    log_text = get_recent_logs(120)
    buf = io.BytesIO(log_text.encode("utf-8"))
    buf.name = "waguri_recent_logs.txt"
    await message.reply_document(buf, caption="🪵 Recent Waguri logs (last 120 lines)")


@Client.on_message(filters.command("allowuser") & filters.user(OWNER_ID))
async def allow_user_handler(client: Client, message: Message):
    args = (message.text or "").split()[1:]
    if not args or not args[0].lstrip("-").isdigit():
        users = list_allowed_users()
        await message.reply_text(f"Usage: /allowuser USER_ID\nCurrent extra users: {users or 'None'}")
        return
    uid = int(args[0])
    add_allowed_user(uid)
    await message.reply_text(f"✅ Authorized user <code>{uid}</code>.", parse_mode=enums.ParseMode.HTML)


@Client.on_message(filters.command("revokeuser") & filters.user(OWNER_ID))
async def revoke_user_handler(client: Client, message: Message):
    args = (message.text or "").split()[1:]
    if not args or not args[0].lstrip("-").isdigit():
        await message.reply_text("Usage: /revokeuser USER_ID")
        return
    uid = int(args[0])
    removed = remove_allowed_user(uid)
    await message.reply_text(f"✅ Revoked user <code>{uid}</code>." if removed else "User was not in the allowlist.", parse_mode=enums.ParseMode.HTML)

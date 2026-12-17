"""Automation & Power Hub for Waguri.

Commands (authorized users / owner):
    /autodetect on|off               — auto-trigger downloaders when pasting bare links
    /mirror add|remove|list|clear    — auto-copy new posts from source chat to target chat
    /retry                           — retry failed links recorded from previous runs
    /setname <template>              — smart filename template ({index}, {title}, {ext})
    /clearname                       — reset filename template
    /plugins                         — compact command hub for all installed features
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import Message

from plugins.helpers import authorized_filter, get_actor_id, get_destination

logger = logging.getLogger(__name__)
DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))
AUTOMATION_FILE = DATA_DIR / "automation.json"


def _load_state() -> dict:
    try:
        if AUTOMATION_FILE.is_file():
            return json.loads(AUTOMATION_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {"autodetect": {}, "mirrors": {}, "name_templates": {}, "failed_links": []}


def _save_state(state: dict) -> None:
    AUTOMATION_FILE.parent.mkdir(parents=True, exist_ok=True)
    AUTOMATION_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def apply_name_template(template: str, *, title: str, ext: str = "", index: int = 1) -> str:
    """Format a smart filename template such as '{index} - {title} [Mukesh]{ext}'."""
    clean_ext = ext if not ext or ext.startswith(".") else f".{ext}"
    safe_title = re.sub(r'[\\/:*?"<>|]+', "_", title or "file").strip()
    out = template.replace("{index}", f"{index:02d}").replace("{title}", safe_title).replace("{ext}", clean_ext)
    if clean_ext and not out.lower().endswith(clean_ext.lower()):
        out += clean_ext
    return out.strip()


def record_failed_link(link: str) -> None:
    state = _load_state()
    failed = list(state.get("failed_links") or [])
    if link and link not in failed:
        failed.append(link)
        state["failed_links"] = failed[-100:]
        _save_state(state)


def detect_link_command(text: str) -> tuple[str, str] | None:
    """Match a bare URL in chat text to the right downloader command."""
    if not text or text.startswith("/"):
        return None
    m = re.search(r"https?://[^\s<>\"']+", text)
    if not m:
        return None
    url = m.group(0).strip(".,;)")
    low = url.lower()
    if any(h in low for h in ("youtube.com/", "youtu.be/")):
        return ("ytdl", url)
    if "instagram.com/" in low:
        return ("igdl", url)
    if any(h in low for h in ("reddit.com/", "redd.it/", "v.redd.it/")):
        return ("redditdl", url)
    if any(h in low for h in ("pinterest.com/", "pin.it/")):
        return ("pindl", url)
    if any(h in low for h in ("x.com/", "twitter.com/", "fxtwitter.com/", "vxtwitter.com/")):
        return ("xdl", url)
    if any(h in low for h in ("terabox.com/", "1024terabox.com/", "teraboxapp.com/", "terasharelink.com/", "4funbox.com/")):
        return ("terabox", url)
    if "drive.google.com/" in low:
        return ("gdl", url)
    return None


@Client.on_message(filters.command("autodetect") & authorized_filter())
async def autodetect_command(client: Client, message: Message):
    actor_id = str(get_actor_id(message))
    args = (message.text or "").split()[1:]
    state = _load_state()
    if not args or args[0].lower() not in {"on", "off"}:
        cur = "ON ✅" if state.get("autodetect", {}).get(actor_id) else "OFF"
        await message.reply_text(f"🔗 Auto-detect bare links is currently: <b>{cur}</b>\nUsage: <code>/autodetect on</code> or <code>/autodetect off</code>", parse_mode=ParseMode.HTML)
        return
    enabled = args[0].lower() == "on"
    state.setdefault("autodetect", {})[actor_id] = enabled
    _save_state(state)
    await message.reply_text(f"✅ Auto-detect mode turned <b>{'ON' if enabled else 'OFF'}</b>.", parse_mode=ParseMode.HTML)


@Client.on_message(filters.command("setname") & authorized_filter())
async def setname_command(client: Client, message: Message):
    actor_id = str(get_actor_id(message))
    tmpl = (message.text or "").partition(" ")[2].strip()
    if not tmpl:
        await message.reply_text(
            "📝 <b>Smart Filename Template</b>\n\n"
            "Example:\n<code>/setname {index} - {title} [Extracted by Mukesh]{ext}</code>\n\n"
            "Placeholders: <code>{index}</code>, <code>{title}</code>, <code>{ext}</code>\n"
            "Clear with <code>/clearname</code>.",
            parse_mode=ParseMode.HTML,
        )
        return
    state = _load_state()
    state.setdefault("name_templates", {})[actor_id] = tmpl[:160]
    _save_state(state)
    sample = apply_name_template(tmpl[:160], title="Polity Lecture", ext=".mp4", index=1)
    await message.reply_text(f"✅ Template saved!\nPreview: <code>{sample}</code>", parse_mode=ParseMode.HTML)


@Client.on_message(filters.command("clearname") & authorized_filter())
async def clearname_command(client: Client, message: Message):
    actor_id = str(get_actor_id(message))
    state = _load_state()
    state.get("name_templates", {}).pop(actor_id, None)
    _save_state(state)
    await message.reply_text("✅ Custom filename template cleared.")


@Client.on_message(filters.command("mirror") & authorized_filter())
async def mirror_command(client: Client, message: Message):
    args = (message.text or "").split()[1:]
    state = _load_state()
    mirrors: dict = state.setdefault("mirrors", {})
    sub = args[0].lower() if args else "list"

    if sub == "list":
        if not mirrors:
            await message.reply_text("🪞 No mirror rules configured.\nUsage: <code>/mirror add &lt;src_chat_id&gt; [dest_chat_id]</code>", parse_mode=ParseMode.HTML)
            return
        lines = ["🪞 <b>Active Mirror Rules</b>"]
        for src, dst in mirrors.items():
            lines.append(f"• <code>{src}</code> → <code>{dst}</code>")
        await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
        return

    if sub == "clear":
        state["mirrors"] = {}
        _save_state(state)
        await message.reply_text("🪞 All mirror rules cleared.")
        return

    if sub == "remove" and len(args) >= 2:
        if mirrors.pop(str(args[1]), None) is not None:
            _save_state(state)
            await message.reply_text(f"✅ Removed mirror for <code>{args[1]}</code>.", parse_mode=ParseMode.HTML)
        else:
            await message.reply_text("⚠️ No mirror found for that chat ID.")
        return

    if sub == "add" and len(args) >= 2:
        src_id = str(args[1])
        if len(args) >= 3:
            dst_id = int(args[2])
        else:
            dst_id, _ = await get_destination(message, get_actor_id(message), client=client)
        mirrors[src_id] = int(dst_id)
        _save_state(state)
        await message.reply_text(f"✅ Mirror added: <code>{src_id}</code> → <code>{dst_id}</code>", parse_mode=ParseMode.HTML)
        return

    await message.reply_text(
        "🪞 <b>Mirror Usage</b>\n"
        "• <code>/mirror add &lt;src_chat_id&gt; [dest_chat_id]</code>\n"
        "• <code>/mirror remove &lt;src_chat_id&gt;</code>\n"
        "• <code>/mirror list</code> | <code>/mirror clear</code>",
        parse_mode=ParseMode.HTML,
    )


@Client.on_message(filters.command("retry") & authorized_filter())
async def retry_command(client: Client, message: Message):
    state = _load_state()
    failed = list(state.get("failed_links") or [])
    if not failed:
        await message.reply_text("✅ No failed links queued for retry!")
        return
    preview = "\n".join(f"{i}. <code>{link}</code>" for i, link in enumerate(failed[:15], start=1))
    state["failed_links"] = []
    _save_state(state)
    await message.reply_text(
        f"🔁 <b>Failed Links ({len(failed)}) — cleared from queue:</b>\n\n{preview}",
        parse_mode=ParseMode.HTML,
    )


@Client.on_message(filters.command("plugins") & authorized_filter())
async def plugins_hub_command(client: Client, message: Message):
    await message.reply_text(
        "🧩 <b>Waguri Power Plugin Hub</b>\n\n"
        "<b>Downloaders</b>\n"
        "• <code>/ytdl</code> · <code>/igdl</code> · <code>/pindl</code> · <code>/redditdl</code>\n"
        "• <code>/xdl</code> · <code>/music</code> · <code>/terabox</code> · <code>/gdl</code> · <code>/dl</code>\n\n"
        "<b>PDF &amp; OCR Tools</b>\n"
        "• <code>/ocr</code> · <code>/epub2pdf</code> · <code>/pdf2img</code> · <code>/pdf2epub</code>\n"
        "• <code>/mergepdf</code> · <code>/splitpdf</code> · <code>/watermark</code>\n\n"
        "<b>Video &amp; Audio Tools</b>\n"
        "• <code>/compress</code> · <code>/split</code> · <code>/toaudio</code> · <code>/trim</code> · <code>/sub</code>\n\n"
        "<b>Automation &amp; Branding</b>\n"
        "• <code>/autodetect on|off</code> · <code>/mirror</code> · <code>/retry</code>\n"
        "• <code>/setname</code> · <code>/replaceword</code> · <code>/setthumb</code> · <code>/settings</code>",
        parse_mode=ParseMode.HTML,
    )


@Client.on_message(filters.channel | filters.group, group=40)
async def mirror_listener(client: Client, message: Message):
    state = _load_state()
    mirrors = state.get("mirrors") or {}
    if not mirrors:
        return
    dst = mirrors.get(str(message.chat.id))
    if not dst:
        return
    try:
        await message.copy(chat_id=int(dst))
    except Exception as exc:
        logger.debug("Mirror copy failed %s -> %s: %s", message.chat.id, dst, exc)


@Client.on_message(filters.text & authorized_filter() & ~filters.regex(r"^/"), group=50)
async def autodetect_listener(client: Client, message: Message):
    state = _load_state()
    actor_id = str(get_actor_id(message))
    if not state.get("autodetect", {}).get(actor_id):
        return
    match = detect_link_command(message.text or "")
    if not match:
        return
    cmd, url = match
    await message.reply_text(
        f"🔗 Detected <b>{cmd.upper()}</b> link — run:\n<code>/{cmd} {url}</code>",
        parse_mode=ParseMode.HTML,
    )

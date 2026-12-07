"""EPUB-to-PDF and PDF-to-Image converters for Waguri.

Commands (authorized users / owner):
    /epub2pdf          (reply to an .epub file, or caption an .epub file)
    /pdf2img [range|images|zip]  (reply to a .pdf file, or caption a .pdf file)
"""
from __future__ import annotations

import asyncio
import gc
import hashlib
import html
import logging
import os
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb

try:
    import fitz  # PyMuPDF
except Exception:
    fitz = None

logger = logging.getLogger(__name__)

_CONVERT_LOCK = asyncio.Lock()
MAX_RENDER_PAGES = max(1, int(os.environ.get("PDF2IMG_MAX_PAGES", "30") or 30))
RENDER_DPI = max(72, min(300, int(os.environ.get("PDF2IMG_DPI", "180") or 180)))

# token -> (actor_id, chat_id, message_id, created_at)
_PENDING_PDF_JOBS: dict[str, tuple[int, int, int, float]] = {}
_PENDING_TTL_SECONDS = 900.0


def _prune_pending_pdf_jobs() -> None:
    now = time.time()
    expired = [k for k, (_, _, _, ts) in _PENDING_PDF_JOBS.items() if now - ts > _PENDING_TTL_SECONDS]
    for k in expired:
        _PENDING_PDF_JOBS.pop(k, None)
    if len(_PENDING_PDF_JOBS) > 200:
        oldest = sorted(_PENDING_PDF_JOBS.items(), key=lambda kv: kv[1][3])
        for k, _ in oldest[: len(_PENDING_PDF_JOBS) - 200]:
            _PENDING_PDF_JOBS.pop(k, None)


def parse_page_range(spec: str, total_pages: int) -> list[int]:
    """Parse a 1-based page spec like '1-5,8,10-12' into sorted 0-based indices."""
    if total_pages <= 0:
        return []
    raw = (spec or "").strip().lower()
    if not raw or raw in {"all", "pages"}:
        return list(range(total_pages))

    indices: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            pieces = token.split("-", 1)
            if len(pieces) != 2 or not pieces[0].strip().isdigit() or not pieces[1].strip().isdigit():
                raise ValueError(f"Invalid page range '{token}'. Example: 1-5 or 1,3,7")
            start = int(pieces[0].strip())
            end = int(pieces[1].strip())
            if start < 1 or end < start:
                raise ValueError(f"Invalid page range '{token}'.")
            for p in range(start, min(end, total_pages) + 1):
                indices.add(p - 1)
        elif token.isdigit():
            p = int(token)
            if p < 1:
                raise ValueError("Page numbers must be >= 1.")
            if p <= total_pages:
                indices.add(p - 1)
        else:
            raise ValueError(f"Invalid page token '{token}'. Example: 1-5 or 2,4")
    return sorted(indices)


def _convert_epub_to_pdf_sync(epub_path: Path, out_pdf_path: Path) -> tuple[int, int]:
    """Convert an EPUB file to PDF via PyMuPDF. Returns (page_count, size_bytes)."""
    if fitz is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed. Rebuild with updated requirements.txt.")
    with fitz.open(str(epub_path)) as doc:
        page_count = len(doc)
        pdf_bytes = doc.convert_to_pdf()
    with fitz.open("pdf", pdf_bytes) as pdf_doc:
        pdf_doc.save(str(out_pdf_path), garbage=3, deflate=True)
        page_count = len(pdf_doc)
    return page_count, out_pdf_path.stat().st_size


def _render_pdf_pages_sync(pdf_path: Path, out_dir: Path, page_spec: str, limit: int | None = None) -> tuple[int, list[Path]]:
    """Render selected PDF pages to JPEG images."""
    if fitz is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed. Rebuild with updated requirements.txt.")
    out_files: list[Path] = []
    with fitz.open(str(pdf_path)) as doc:
        total = len(doc)
        indices = parse_page_range(page_spec, total)
        if limit is not None:
            indices = indices[:limit]
        for idx in indices:
            page = doc.load_page(idx)
            pix = page.get_pixmap(dpi=RENDER_DPI, alpha=False)
            out_img = out_dir / f"page_{idx + 1:04d}.jpg"
            pix.save(str(out_img), output="jpeg", jpg_quality=90)
            out_files.append(out_img)
    return total, out_files



def _render_pdf_to_zip_sync(
    pdf_path: Path,
    zip_path: Path,
    page_spec: str,
    progress_state: dict[str, str],
) -> tuple[int, int]:
    """Stream-render PDF pages into a ZIP in 25-page chunks, flushing MuPDF's
    C-level object store so large 100MB+ PDFs never hit container OOM."""
    if fitz is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed. Rebuild with updated requirements.txt.")
    with fitz.open(str(pdf_path)) as probe:
        total = len(probe)
    indices = parse_page_range(page_spec, total)
    dpi = min(RENDER_DPI, 120) if len(indices) > 40 else RENDER_DPI
    rendered = 0
    chunk_size = 25

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
        for chunk_start in range(0, len(indices), chunk_size):
            chunk = indices[chunk_start : chunk_start + chunk_size]
            with fitz.open(str(pdf_path)) as doc:
                for offset, idx in enumerate(chunk, start=1):
                    pos = chunk_start + offset
                    page = doc.load_page(idx)
                    pix = page.get_pixmap(dpi=dpi, alpha=False)
                    img_bytes = pix.tobytes(output="jpeg", jpg_quality=82)
                    zf.writestr(f"page_{idx + 1:04d}.jpg", img_bytes)
                    rendered += 1
                    del pix, img_bytes
                    if pos % 5 == 0 or pos == len(indices):
                        progress_state["text"] = f"Rendering page {pos}/{len(indices)} into ZIP ({dpi} DPI)..."
            try:
                fitz.TOOLS.store_shrink(100)
            except Exception:
                pass
            gc.collect()
    return total, rendered

def _extract_pdf_images_sync(pdf_path: Path, out_dir: Path, page_spec: str = "all") -> tuple[int, list[Path]]:
    """Extract embedded images from a PDF, deduplicated by xref."""
    if fitz is None:
        raise RuntimeError("PyMuPDF (pymupdf) is not installed. Rebuild with updated requirements.txt.")
    out_files: list[Path] = []
    seen_xrefs: set[int] = set()
    with fitz.open(str(pdf_path)) as doc:
        total = len(doc)
        indices = parse_page_range(page_spec, total)
        counter = 0
        for p_idx in indices:
            for img_info in doc.get_page_images(p_idx, full=True):
                xref = int(img_info[0])
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                extracted = doc.extract_image(xref)
                if not extracted or not extracted.get("image"):
                    continue
                w = int(extracted.get("width") or 0)
                h = int(extracted.get("height") or 0)
                # Skip tiny 1px / decorative spacer images
                if w < 32 or h < 32:
                    continue
                ext = str(extracted.get("ext") or "png").lower()
                if ext not in {"png", "jpg", "jpeg", "webp"}:
                    ext = "png"
                counter += 1
                out_img = out_dir / f"img_{counter:04d}_p{p_idx + 1}.{ext}"
                out_img.write_bytes(extracted["image"])
                out_files.append(out_img)
    return total, out_files


def _find_source_document(message: Message, expected_ext: str) -> tuple[Message | None, object | None]:
    for candidate in (message, getattr(message, "reply_to_message", None)):
        if not candidate:
            continue
        doc = getattr(candidate, "document", None)
        if not doc:
            continue
        fname = str(getattr(doc, "file_name", "") or "").lower()
        mime = str(getattr(doc, "mime_type", "") or "").lower()
        if fname.endswith(expected_ext) or expected_ext.lstrip(".") in mime:
            return candidate, doc
    return None, None


@Client.on_message(filters.command(["epub2pdf", "epubtopdf"]) & authorized_filter())
async def epub2pdf_command(client: Client, message: Message):
    if fitz is None:
        await message.reply_text("❌ PyMuPDF is not installed. Rebuild the image with updated requirements.txt.")
        return

    src_msg, doc = _find_source_document(message, ".epub")
    if not src_msg or not doc:
        await message.reply_text(
            "📚 Reply to an <code>.epub</code> file with <code>/epub2pdf</code> (or send the EPUB with <code>/epub2pdf</code> as caption).",
            parse_mode=ParseMode.HTML,
        )
        return

    actor_id = get_actor_id(message)
    try:
        target_chat, thread_id = await get_destination(message, actor_id, client=client)
    except LookupError as exc:
        await message.reply_text(f"🎯 {exc}")
        return

    if target_chat != message.chat.id and not await ensure_peer(client, target_chat):
        await message.reply_text("❌ The bot cannot access the configured destination.")
        return

    if _CONVERT_LOCK.locked():
        await message.reply_text("⏳ Another document conversion is running. Please wait.")
        return

    orig_name = str(getattr(doc, "file_name", None) or "book.epub")
    stem = Path(orig_name).stem or "book"
    status_box = StatusBox(None, message.reply_text, owner_key=actor_id)
    await status_box.update(f"📥 Downloading <code>{html.escape(orig_name)}</code>...", force=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-epub2pdf-", dir="/tmp"))

    try:
        async with _CONVERT_LOCK:
            in_path = temp_dir / orig_name
            downloaded = await client.download_media(src_msg, file_name=str(in_path))
            if not downloaded or not Path(downloaded).is_file():
                raise RuntimeError("Could not download the EPUB file from Telegram.")

            await status_box.update("⚙️ Converting EPUB to PDF...", force=True)
            out_pdf = temp_dir / f"{stem}.pdf"
            page_count, size_bytes = await asyncio.to_thread(_convert_epub_to_pdf_sync, Path(downloaded), out_pdf)

        async def on_upload(text: str):
            await status_box.update(text)

        progress = _progress_cb(on_upload, f"⬆️ Uploading {out_pdf.name}")
        await status_box.update(f"⬆️ Uploading PDF ({page_count} pages, {size_bytes / (1024*1024):.2f} MB)...", force=True)
        await safe_execute(
            client.send_document,
            chat_id=target_chat,
            document=str(out_pdf),
            caption=f"📄 {stem}.pdf ({page_count} pages)",
            parse_mode=ParseMode.DISABLED,
            message_thread_id=thread_id,
            progress=progress,
        )
        await status_box.update(
            f"✅ Converted <b>{html.escape(orig_name)}</b> → <b>{html.escape(out_pdf.name)}</b> ({page_count} pages).",
            force=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("/epub2pdf failed")
        await status_box.update(f"❌ EPUB to PDF conversion failed: {str(exc)[:600]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


async def _run_pdf2img_job(
    client: Client,
    reply_msg: Message,
    src_msg: Message,
    doc_obj,
    actor_id: int,
    mode: str,
    page_spec: str,
) -> None:
    try:
        target_chat, thread_id = await get_destination(reply_msg, actor_id, client=client)
    except LookupError as exc:
        await reply_msg.reply_text(f"🎯 {exc}")
        return

    if target_chat != reply_msg.chat.id and not await ensure_peer(client, target_chat):
        await reply_msg.reply_text("❌ The bot cannot access the configured destination.")
        return

    if _CONVERT_LOCK.locked():
        await reply_msg.reply_text("⏳ Another document conversion is running. Please wait.")
        return

    orig_name = str(getattr(doc_obj, "file_name", None) or "document.pdf")
    stem = Path(orig_name).stem or "document"
    status_box = StatusBox(None, reply_msg.reply_text, owner_key=actor_id)
    await status_box.update(f"📥 Downloading <code>{html.escape(orig_name)}</code>...", force=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-pdf2img-", dir="/tmp"))

    try:
        async with _CONVERT_LOCK:
            in_path = temp_dir / orig_name
            downloaded = await client.download_media(src_msg, file_name=str(in_path))
            if not downloaded or not Path(downloaded).is_file():
                raise RuntimeError("Could not download the PDF file from Telegram.")

            out_dir = temp_dir / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            if mode == "images":
                await status_box.update("📷 Extracting embedded images from PDF...", force=True)
                total_pages, files = await asyncio.to_thread(_extract_pdf_images_sync, Path(downloaded), out_dir, page_spec or "all")
            elif mode == "zip":
                zip_path = temp_dir / f"{stem}_pages.zip"
                progress_state = {"text": "Rendering PDF pages into ZIP..."}
                await status_box.update("📦 Rendering PDF pages into ZIP...", force=True)
                z_task = asyncio.create_task(
                    asyncio.to_thread(_render_pdf_to_zip_sync, Path(downloaded), zip_path, page_spec or "all", progress_state)
                )
                last_z = ""
                while not z_task.done():
                    await asyncio.sleep(2.5)
                    cur = progress_state.get("text", "")
                    if cur and cur != last_z:
                        last_z = cur
                        await status_box.update(f"📦 {cur}")
                total_pages, rendered_count = await z_task

                async def on_zip_upload(text: str):
                    await status_box.update(text)

                zip_progress = _progress_cb(on_zip_upload, f"⬆️ Uploading {zip_path.name}")
                await status_box.update(
                    f"⬆️ Uploading ZIP ({rendered_count} pages, {zip_path.stat().st_size / (1024*1024):.1f} MB)...",
                    force=True,
                )
                await safe_execute(
                    client.send_document,
                    chat_id=target_chat,
                    document=str(zip_path),
                    caption=f"📦 {stem} — {rendered_count} page(s) (from {total_pages} pages)",
                    parse_mode=ParseMode.DISABLED,
                    message_thread_id=thread_id,
                    progress=zip_progress,
                )
                await status_box.update(
                    f"✅ Sent ZIP with <b>{rendered_count}</b> rendered pages from <b>{html.escape(orig_name)}</b>.",
                    force=True,
                )
                return
            else:
                await status_box.update("🖼 Rendering PDF pages to images...", force=True)
                total_pages, files = await asyncio.to_thread(_render_pdf_pages_sync, Path(downloaded), out_dir, page_spec or "all", MAX_RENDER_PAGES)

        if not files:
            await status_box.update(
                "ℹ️ No embedded images found in this PDF. Try rendering pages instead (`/pdf2img 1-5`).",
                force=True,
            )
            return

        if mode == "zip" or len(files) > 20:
            zip_path = temp_dir / f"{stem}_images.zip"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for f in files:
                    zf.write(f, f.name)
            await status_box.update(f"⬆️ Uploading ZIP ({len(files)} images)...", force=True)
            await safe_execute(
                client.send_document,
                chat_id=target_chat,
                document=str(zip_path),
                caption=f"📦 {stem} — {len(files)} image(s) (from {total_pages} pages)",
                parse_mode=ParseMode.DISABLED,
                message_thread_id=thread_id,
            )
        elif len(files) == 1:
            await safe_execute(
                client.send_photo,
                chat_id=target_chat,
                photo=str(files[0]),
                caption=f"🖼 {stem} ({files[0].name})",
                parse_mode=ParseMode.DISABLED,
                message_thread_id=thread_id,
            )
        else:
            media_group = [
                InputMediaPhoto(
                    str(f),
                    caption=(f"🖼 {stem} ({len(files)} images)" if idx == 0 else ""),
                    parse_mode=ParseMode.DISABLED,
                )
                for idx, f in enumerate(files)
            ]
            for start in range(0, len(media_group), 10):
                await safe_execute(
                    client.send_media_group,
                    chat_id=target_chat,
                    media=media_group[start : start + 10],
                    message_thread_id=thread_id,
                )

        await status_box.update(f"✅ Sent <b>{len(files)}</b> image(s) from <b>{html.escape(orig_name)}</b>.", force=True)
    except Exception as exc:  # noqa: BLE001
        logger.exception("/pdf2img failed")
        await status_box.update(f"❌ PDF to image failed: {str(exc)[:600]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command(["pdf2img", "pdftoimg"]) & authorized_filter())
async def pdf2img_command(client: Client, message: Message):
    if fitz is None:
        await message.reply_text("❌ PyMuPDF is not installed. Rebuild the image with updated requirements.txt.")
        return

    src_msg, doc = _find_source_document(message, ".pdf")
    if not src_msg or not doc:
        await message.reply_text(
            "📄 Reply to a <code>.pdf</code> file with <code>/pdf2img</code>, <code>/pdf2img 1-5</code>, or <code>/pdf2img images</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    actor_id = get_actor_id(message)
    command = getattr(message, "command", None) or []
    args = [str(item).strip() for item in command[1:] if str(item).strip()]
    if not args:
        args = (message.text or "").split()[1:]

    if args:
        arg0 = args[0].lower()
        if arg0 in {"images", "extract", "img"}:
            spec = args[1] if len(args) > 1 else "all"
            await _run_pdf2img_job(client, message, src_msg, doc, actor_id, "images", spec)
            return
        if arg0 == "zip":
            spec = args[1] if len(args) > 1 else "all"
            await _run_pdf2img_job(client, message, src_msg, doc, actor_id, "zip", spec)
            return
        try:
            parse_page_range(arg0, 999999)
        except ValueError as exc:
            await message.reply_text(str(exc))
            return
        await _run_pdf2img_job(client, message, src_msg, doc, actor_id, "pages", arg0)
        return

    _prune_pending_pdf_jobs()
    token = hashlib.sha256(f"{actor_id}:{src_msg.chat.id}:{src_msg.id}:{time.time()}".encode()).hexdigest()[:12]
    _PENDING_PDF_JOBS[token] = (actor_id, src_msg.chat.id, src_msg.id, time.time())
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🖼 Pages 1–5", callback_data=f"pdf2img_pick:{token}:p1_5"),
                InlineKeyboardButton(f"🖼 All (max {MAX_RENDER_PAGES})", callback_data=f"pdf2img_pick:{token}:all"),
            ],
            [
                InlineKeyboardButton("📷 Embedded Images", callback_data=f"pdf2img_pick:{token}:images"),
                InlineKeyboardButton("📦 All Pages (ZIP)", callback_data=f"pdf2img_pick:{token}:zip"),
            ],
            [InlineKeyboardButton("🛑 Cancel", callback_data=f"pdf2img_pick:{token}:cancel")],
        ]
    )
    await message.reply_text(
        "🖼 <b>Choose how to convert this PDF to images:</b>",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


@Client.on_callback_query(authorized_filter() & filters.regex(r"^pdf2img_pick:"))
async def pdf2img_picker_callback(client: Client, query: CallbackQuery):
    _, token, choice = query.data.split(":", 2)
    entry = _PENDING_PDF_JOBS.pop(token, None)
    if not entry:
        await query.answer("This picker expired. Run /pdf2img again.", show_alert=True)
        return
    owner_id, chat_id, msg_id, _ = entry
    if get_actor_id(query) != owner_id:
        await query.answer("Only the requester can choose.", show_alert=True)
        return
    await query.answer()
    if choice == "cancel":
        await query.message.edit_text("🛑 PDF to image cancelled.")
        return

    src_msg = await client.get_messages(chat_id, msg_id)
    doc = getattr(src_msg, "document", None) if src_msg else None
    if not src_msg or not doc:
        await query.message.edit_text("❌ Could not locate the original PDF message.")
        return

    await query.message.delete()
    if choice == "p1_5":
        await _run_pdf2img_job(client, query.message, src_msg, doc, owner_id, "pages", "1-5")
    elif choice == "images":
        await _run_pdf2img_job(client, query.message, src_msg, doc, owner_id, "images", "all")
    elif choice == "zip":
        await _run_pdf2img_job(client, query.message, src_msg, doc, owner_id, "zip", "all")
    else:
        await _run_pdf2img_job(client, query.message, src_msg, doc, owner_id, "pages", "all")

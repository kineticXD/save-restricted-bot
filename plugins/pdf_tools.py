"""PDF Power Tools for Waguri (powered by PyMuPDF).

Commands (authorized users / owner):
    /mergepdf start | add | done | cancel   — combine multiple PDFs into one
    /splitpdf <range>                       — reply to a PDF to extract pages (e.g. /splitpdf 1-10,15)
    /watermark <text>                       — reply to a PDF to stamp diagonal watermark text
    /pdf2epub                               — reply to a PDF to convert it into a readable EPUB
"""
from __future__ import annotations

import asyncio
import gc
import html
import logging
import shutil
import tempfile
import zipfile
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import Message

from plugins.doc_convert import parse_page_range
from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox

try:
    import fitz  # PyMuPDF
except Exception:
    fitz = None

logger = logging.getLogger(__name__)
_MERGE_QUEUE: dict[int, list[tuple[int, int, str]]] = {}


def _find_pdf_msg(message: Message) -> tuple[Message | None, str]:
    for cand in (message, getattr(message, "reply_to_message", None)):
        if not cand:
            continue
        doc = getattr(cand, "document", None)
        if doc:
            fname = str(getattr(doc, "file_name", "") or "document.pdf")
            mime = str(getattr(doc, "mime_type", "") or "").lower()
            if fname.lower().endswith(".pdf") or "pdf" in mime:
                return cand, fname
    return None, ""


def split_pdf_sync(src_pdf: Path, out_pdf: Path, page_spec: str) -> int:
    if fitz is None:
        raise RuntimeError("PyMuPDF is not installed.")
    with fitz.open(str(src_pdf)) as doc:
        indices = parse_page_range(page_spec, len(doc))
        if not indices:
            raise ValueError("No valid pages matched that range.")
        out = fitz.open()
        try:
            for idx in indices:
                out.insert_pdf(doc, from_page=idx, to_page=idx)
            out.save(str(out_pdf), deflate=True)
        finally:
            out.close()
    return len(indices)


def watermark_pdf_sync(src_pdf: Path, out_pdf: Path, text: str) -> int:
    if fitz is None:
        raise RuntimeError("PyMuPDF is not installed.")
    label = (text or "").strip()[:80]
    if not label:
        raise ValueError("Watermark text cannot be empty.")
    with fitz.open(str(src_pdf)) as doc:
        count = len(doc)
        for page in doc:
            rect = page.rect
            fontsize = max(18, min(48, rect.width / 14))
            pt = fitz.Point(rect.width * 0.16, rect.height * 0.56)
            page.insert_text(
                pt,
                label,
                fontsize=fontsize,
                color=(0.45, 0.45, 0.45),
                fill_opacity=0.22,
                rotate=35,
            )
        doc.save(str(out_pdf), deflate=True)
    return count


def merge_pdfs_sync(pdf_paths: list[Path], out_pdf: Path) -> int:
    if fitz is None:
        raise RuntimeError("PyMuPDF is not installed.")
    merged = fitz.open()
    total = 0
    try:
        for p in pdf_paths:
            with fitz.open(str(p)) as src:
                total += len(src)
                merged.insert_pdf(src)
            gc.collect()
        merged.save(str(out_pdf), deflate=True)
    finally:
        merged.close()
    return total


def pdf_to_epub_sync(src_pdf: Path, out_epub: Path, title: str) -> int:
    """Convert a PDF into a clean standards-compliant EPUB3 using pure Python zipfile + PyMuPDF."""
    if fitz is None:
        raise RuntimeError("PyMuPDF is not installed.")
    chapters: list[tuple[str, str]] = []
    with fitz.open(str(src_pdf)) as doc:
        page_count = len(doc)
        for idx, page in enumerate(doc, start=1):
            raw_txt = page.get_text("text").strip()
            paras = [f"<p>{html.escape(p.strip())}</p>" for p in raw_txt.splitlines() if p.strip()]
            body = "\n".join(paras) if paras else "<p><i>[Image / non-text page]</i></p>"
            xhtml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<html xmlns="http://www.w3.org/1999/xhtml"><head>'
                f'<title>Page {idx}</title></head><body><h2>Page {idx}</h2>{body}</body></html>'
            )
            chapters.append((f"page_{idx:04d}.xhtml", xhtml))

    safe_title = html.escape(title or "Document")
    manifest_items = "\n".join(
        f'    <item id="p{i}" href="{name}" media-type="application/xhtml+xml"/>'
        for i, (name, _) in enumerate(chapters, start=1)
    )
    spine_items = "\n".join(f'    <itemref idref="p{i}"/>' for i in range(1, len(chapters) + 1))
    nav_items = "\n".join(f'      <li><a href="{name}">Page {i}</a></li>' for i, (name, _) in enumerate(chapters, start=1))

    container_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>'
        '</container>'
    )
    content_opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="uid">waguri-{safe_title[:24]}</dc:identifier>'
        f'<dc:title>{safe_title}</dc:title><dc:language>en</dc:language></metadata>'
        '<manifest>\n'
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>\n'
        f'{manifest_items}\n'
        '</manifest>'
        f'<spine>\n{spine_items}\n</spine></package>'
    )
    nav_xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
        '<head><title>Contents</title></head><body><nav epub:type="toc"><h1>Contents</h1><ol>\n'
        f'{nav_items}\n</ol></nav></body></html>'
    )

    with zipfile.ZipFile(out_epub, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", content_opf)
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml)
        for name, xhtml in chapters:
            zf.writestr(f"OEBPS/{name}", xhtml)
    return page_count


@Client.on_message(filters.command("splitpdf") & authorized_filter())
async def splitpdf_command(client: Client, message: Message):
    src, fname = _find_pdf_msg(message)
    args = (message.text or "").split()[1:]
    if not src or not args:
        await message.reply_text("Reply to a PDF with <code>/splitpdf 1-10</code> (or <code>/splitpdf 1-5,12</code>).", parse_mode=ParseMode.HTML)
        return
    actor_id = get_actor_id(message)
    target_chat, thread_id = await get_destination(message, actor_id, client=client)
    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-splitpdf-", dir="/tmp"))
    try:
        await status.update(f"📥 Downloading {fname}...", force=True)
        in_path = Path(await client.download_media(src, file_name=str(temp_dir / fname)))
        out_path = temp_dir / f"{in_path.stem}_pages.pdf"
        count = await asyncio.to_thread(split_pdf_sync, in_path, out_path, args[0])
        await safe_execute(client.send_document, chat_id=target_chat, document=str(out_path), caption=f"✂️ {out_path.name} ({count} pages)", parse_mode=ParseMode.DISABLED, message_thread_id=thread_id)
        await status.update(f"✅ Extracted {count} page(s) into {out_path.name}.", force=True)
    except Exception as exc:
        logger.exception("/splitpdf failed")
        await status.update(f"❌ PDF split failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("watermark") & authorized_filter())
async def watermark_command(client: Client, message: Message):
    src, fname = _find_pdf_msg(message)
    wm_text = (message.text or "").partition(" ")[2].strip()
    if not src or not wm_text:
        await message.reply_text("Reply to a PDF with <code>/watermark @NotSoErudite</code>", parse_mode=ParseMode.HTML)
        return
    actor_id = get_actor_id(message)
    target_chat, thread_id = await get_destination(message, actor_id, client=client)
    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-wm-", dir="/tmp"))
    try:
        await status.update(f"📥 Downloading {fname}...", force=True)
        in_path = Path(await client.download_media(src, file_name=str(temp_dir / fname)))
        out_path = temp_dir / f"{in_path.stem}_watermarked.pdf"
        await status.update("🖋 Stamping watermark...", force=True)
        pages = await asyncio.to_thread(watermark_pdf_sync, in_path, out_path, wm_text)
        await safe_execute(client.send_document, chat_id=target_chat, document=str(out_path), caption=f"🖋 {out_path.name} ({pages} pages)", parse_mode=ParseMode.DISABLED, message_thread_id=thread_id)
        await status.update(f"✅ Watermark applied to {pages} page(s).", force=True)
    except Exception as exc:
        logger.exception("/watermark failed")
        await status.update(f"❌ Watermark failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("pdf2epub") & authorized_filter())
async def pdf2epub_command(client: Client, message: Message):
    src, fname = _find_pdf_msg(message)
    if not src:
        await message.reply_text("Reply to a PDF with <code>/pdf2epub</code> to convert it into an EPUB e-book.", parse_mode=ParseMode.HTML)
        return
    actor_id = get_actor_id(message)
    target_chat, thread_id = await get_destination(message, actor_id, client=client)
    status = StatusBox(None, message.reply_text, owner_key=actor_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-p2e-", dir="/tmp"))
    try:
        await status.update(f"📥 Downloading {fname}...", force=True)
        in_path = Path(await client.download_media(src, file_name=str(temp_dir / fname)))
        out_path = temp_dir / f"{in_path.stem}.epub"
        await status.update("📖 Converting PDF to EPUB...", force=True)
        pages = await asyncio.to_thread(pdf_to_epub_sync, in_path, out_path, in_path.stem)
        await safe_execute(client.send_document, chat_id=target_chat, document=str(out_path), caption=f"📖 {out_path.name} ({pages} pages)", parse_mode=ParseMode.DISABLED, message_thread_id=thread_id)
        await status.update(f"✅ Converted {pages} page(s) to {out_path.name}.", force=True)
    except Exception as exc:
        logger.exception("/pdf2epub failed")
        await status.update(f"❌ PDF→EPUB failed: {str(exc)[:400]}", force=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("mergepdf") & authorized_filter())
async def mergepdf_command(client: Client, message: Message):
    actor_id = get_actor_id(message)
    args = (message.text or "").split()[1:]
    sub = args[0].lower() if args else ""

    if sub == "cancel":
        _MERGE_QUEUE.pop(actor_id, None)
        await message.reply_text("🛑 Merge queue cleared.")
        return

    if sub == "done":
        queued = _MERGE_QUEUE.pop(actor_id, [])
        if len(queued) < 2:
            await message.reply_text("❌ Add at least 2 PDFs first by replying to each with <code>/mergepdf</code>.", parse_mode=ParseMode.HTML)
            return
        target_chat, thread_id = await get_destination(message, actor_id, client=client)
        status = StatusBox(None, message.reply_text, owner_key=actor_id)
        temp_dir = Path(tempfile.mkdtemp(prefix="waguri-merge-", dir="/tmp"))
        try:
            paths: list[Path] = []
            for idx, (cid, mid, fn) in enumerate(queued, start=1):
                await status.update(f"📥 Downloading PDF {idx}/{len(queued)}: {fn}...", force=True)
                msg_obj = await client.get_messages(cid, mid)
                if msg_obj:
                    p = Path(await client.download_media(msg_obj, file_name=str(temp_dir / f"{idx:03d}_{fn}")))
                    paths.append(p)
            out_path = temp_dir / "merged_document.pdf"
            await status.update(f"📚 Merging {len(paths)} PDFs...", force=True)
            total_pages = await asyncio.to_thread(merge_pdfs_sync, paths, out_path)
            await safe_execute(client.send_document, chat_id=target_chat, document=str(out_path), caption=f"📚 merged_document.pdf ({len(paths)} files, {total_pages} pages)", parse_mode=ParseMode.DISABLED, message_thread_id=thread_id)
            await status.update(f"✅ Merged {len(paths)} PDFs ({total_pages} pages).", force=True)
        except Exception as exc:
            logger.exception("/mergepdf failed")
            await status.update(f"❌ Merge failed: {str(exc)[:400]}", force=True)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
        return

    src, fname = _find_pdf_msg(message)
    if not src:
        cnt = len(_MERGE_QUEUE.get(actor_id, []))
        await message.reply_text(
            f"📚 <b>PDF Merger</b> ({cnt} queued)\n\n"
            "1. Reply to each PDF with <code>/mergepdf</code> to queue it\n"
            "2. Run <code>/mergepdf done</code> to combine &amp; upload\n"
            "3. Run <code>/mergepdf cancel</code> to clear",
            parse_mode=ParseMode.HTML,
        )
        return
    q = _MERGE_QUEUE.setdefault(actor_id, [])
    q.append((src.chat.id, src.id, fname))
    await message.reply_text(f"✅ Added <b>{html.escape(fname)}</b> (#{len(q)} in queue). Send more or run <code>/mergepdf done</code>.", parse_mode=ParseMode.HTML)

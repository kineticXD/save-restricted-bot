"""Complete OCR for images and scanned/non-selectable PDFs using PyMuPDF + Tesseract.

Commands (authorized users / owner):
    /ocr [pdf|text|range]   (reply to a photo/image or .pdf document, or caption it)
    /ocrstatus              (check Tesseract & PyMuPDF readiness)
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import gc
import hashlib
import html
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

# Prevent Tesseract 5 OpenMP thread thrashing / hangs in single-vCPU Docker containers
os.environ.setdefault("OMP_THREAD_LIMIT", "1")

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from plugins.doc_convert import parse_page_range
from plugins.helpers import authorized_filter, ensure_peer, get_actor_id, get_destination, safe_execute
from plugins.save import StatusBox
from plugins.transfer import _progress_cb

try:
    import fitz  # PyMuPDF
except Exception:
    fitz = None

logger = logging.getLogger(__name__)

_OCR_LOCK = asyncio.Lock()
_OCR_CANCEL_EVENTS: dict[int, asyncio.Event] = {}
_PENDING_OCR_JOBS: dict[str, tuple[int, int, int, str, float]] = {}
_PENDING_TTL_SECONDS = 900.0
OCR_LANG = os.environ.get("OCR_LANG", "eng").strip() or "eng"
OCR_MAX_DIM = max(1100, min(2400, int(os.environ.get("OCR_MAX_DIM", "1600") or 1600)))
OCR_PAGE_TIMEOUT = max(15, min(180, int(os.environ.get("OCR_PAGE_TIMEOUT", "45") or 45)))
# Default to 1 worker to stay safely within 512 MB container RAM limits
OCR_WORKERS = max(1, min(3, int(os.environ.get("OCR_WORKERS", "1") or 1)))


def _prune_pending_ocr() -> None:
    now = time.time()
    expired = [k for k, (_, _, _, _, ts) in _PENDING_OCR_JOBS.items() if now - ts > _PENDING_TTL_SECONDS]
    for k in expired:
        _PENDING_OCR_JOBS.pop(k, None)
    if len(_PENDING_OCR_JOBS) > 200:
        oldest = sorted(_PENDING_OCR_JOBS.items(), key=lambda kv: kv[1][4])
        for k, _ in oldest[: len(_PENDING_OCR_JOBS) - 200]:
            _PENDING_OCR_JOBS.pop(k, None)


def find_tessdata_dir() -> str | None:
    env_dir = os.environ.get("TESSDATA_PREFIX", "").strip()
    if env_dir and Path(env_dir).is_dir():
        return env_dir
    for candidate in (
        "/usr/share/tesseract-ocr/5/tessdata",
        "/usr/share/tesseract-ocr/4.00/tessdata",
        "/usr/share/tesseract-ocr/tessdata",
        "/usr/share/tessdata",
    ):
        if Path(candidate).is_dir():
            return candidate
    return None


def _is_ocr_available() -> tuple[bool, str]:
    if fitz is None:
        return False, "PyMuPDF (pymupdf) is missing."
    tess_bin = shutil.which("tesseract")
    tessdata = find_tessdata_dir()
    if not tess_bin and not tessdata:
        return False, "tesseract-ocr is not installed in this container. Rebuild with the updated Dockerfile."
    mode = f"CLI x{OCR_WORKERS}" if tess_bin else "PyMuPDF"
    return True, f"Ready ({mode}, lang={OCR_LANG}, tessdata={tessdata or 'system'})"


def _find_ocr_source(message: Message) -> tuple[Message | None, str, str]:
    """Return (source_message, kind ['photo'|'pdf'], filename)."""
    for candidate in (message, getattr(message, "reply_to_message", None)):
        if not candidate:
            continue
        if getattr(candidate, "photo", None):
            return candidate, "photo", f"article_{candidate.id}.jpg"
        doc = getattr(candidate, "document", None)
        if doc:
            fname = str(getattr(doc, "file_name", "") or "file")
            low = fname.lower()
            mime = str(getattr(doc, "mime_type", "") or "").lower()
            if low.endswith(".pdf") or "pdf" in mime:
                return candidate, "pdf", fname
            if low.endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif")) or mime.startswith("image/"):
                return candidate, "photo", fname
    return None, "", ""


def _render_pixmap_capped(page, max_dim: int):
    """Render page to an RGB pixmap with longest side capped at max_dim pixels."""
    rect = page.rect
    longest = max(float(rect.width), float(rect.height), 1.0)
    zoom = max(1.0, min(2.5, float(max_dim) / longest))
    if longest * zoom > max_dim:
        zoom = float(max_dim) / longest
    return page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)


def _save_pix_fast_jpg(pix, path: Path) -> None:
    """Save pixmap as JPEG (fast to encode & keeps searchable PDF compact)."""
    try:
        pix.save(str(path), jpg_quality=82)
    except TypeError:
        pix.save(str(path))


def _run_tesseract_cli(
    img_path: Path,
    out_base: Path,
    lang: str,
    mode: str,
    cancel_event: asyncio.Event | None = None,
    timeout: int = OCR_PAGE_TIMEOUT,
) -> str:
    """Run tesseract CLI in an isolated OS process with hard timeout and cancel polling.
    When mode == 'pdf', writes <out_base>.pdf. When mode == 'text', returns extracted text.
    """
    tess_bin = shutil.which("tesseract")
    if not tess_bin:
        raise FileNotFoundError("tesseract binary not found")

    cmd = [tess_bin, str(img_path)]
    if mode == "pdf":
        cmd.append(str(out_base))
    else:
        cmd.append("stdout")
    cmd.extend(["-l", lang, "--oem", "1", "--psm", "3"])
    tessdata = find_tessdata_dir()
    if tessdata:
        cmd.extend(["--tessdata-dir", tessdata])
    if mode == "pdf":
        cmd.append("pdf")

    env = os.environ.copy()
    env["OMP_THREAD_LIMIT"] = "1"

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            proc.kill()
            proc.wait()
            raise RuntimeError("Cancelled by user.")
        if time.monotonic() > deadline:
            proc.kill()
            proc.wait()
            raise TimeoutError(f"Tesseract timed out after {timeout}s")
        time.sleep(0.25)

    stdout_bytes, stderr_bytes = proc.communicate()
    if proc.returncode != 0:
        err = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"tesseract exited {proc.returncode}: {err[:300]}")
    if mode == "text":
        return stdout_bytes.decode("utf-8", errors="replace").strip()
    return str(out_base) + ".pdf"


def _ocr_image_to_pdf_sync(img_path: Path, out_pdf_path: Path, lang: str) -> int:
    """Convert a single image into a 1-page searchable PDF with selectable text."""
    if fitz is None:
        raise RuntimeError("PyMuPDF is not installed.")
    with fitz.open(str(img_path)) as img_doc:
        page = img_doc[0]
        pix = _render_pixmap_capped(page, OCR_MAX_DIM)
        if shutil.which("tesseract"):
            tmp_img = out_pdf_path.parent / "_ocr_single.jpg"
            tmp_base = out_pdf_path.parent / "_ocr_single_out"
            _save_pix_fast_jpg(pix, tmp_img)
            del pix
            try:
                gen_pdf = Path(_run_tesseract_cli(tmp_img, tmp_base, lang, "pdf"))
                with fitz.open(str(gen_pdf)) as out_doc:
                    out_doc.save(str(out_pdf_path), garbage=3, deflate=True)
                gen_pdf.unlink(missing_ok=True)
            finally:
                tmp_img.unlink(missing_ok=True)
        else:
            tessdata = find_tessdata_dir()
            kwargs = {"language": lang}
            if tessdata:
                kwargs["tessdata"] = tessdata
            pdf_bytes = pix.pdfocr_tobytes(**kwargs)
            del pix
            with fitz.open("pdf", pdf_bytes) as out_doc:
                out_doc.save(str(out_pdf_path), garbage=3, deflate=True)
    return out_pdf_path.stat().st_size


def _ocr_image_to_text_sync(img_path: Path, lang: str) -> str:
    """Extract plain selectable text from an image via Tesseract."""
    if fitz is None:
        raise RuntimeError("PyMuPDF is not installed.")
    with fitz.open(str(img_path)) as img_doc:
        page = img_doc[0]
        pix = _render_pixmap_capped(page, OCR_MAX_DIM)
        if shutil.which("tesseract"):
            tmp_img = img_path.parent / "_ocr_single_txt.jpg"
            _save_pix_fast_jpg(pix, tmp_img)
            del pix
            try:
                return _run_tesseract_cli(tmp_img, tmp_img, lang, "text")
            finally:
                tmp_img.unlink(missing_ok=True)
        tessdata = find_tessdata_dir()
        kwargs = {"language": lang}
        if tessdata:
            kwargs["tessdata"] = tessdata
        pdf_bytes = pix.pdfocr_tobytes(**kwargs)
        del pix
    with fitz.open("pdf", pdf_bytes) as ocr_doc:
        return ocr_doc[0].get_text("text").strip()


def _ocr_pdf_to_searchable_sync(
    pdf_path: Path,
    out_pdf_path: Path,
    page_spec: str,
    lang: str,
    cancel_event: asyncio.Event,
    progress_state: dict,
) -> tuple[int, int, int]:
    """Make a PDF fully searchable/selectable, running OCR on pages lacking text.
    Uses isolated tesseract CLI subprocesses + 5-page disk chunks to stay safely within 512 MB RAM."""
    if fitz is None:
        raise RuntimeError("PyMuPDF is not installed.")
    tessdata = find_tessdata_dir()
    use_cli = bool(shutil.which("tesseract"))
    with fitz.open(str(pdf_path)) as probe:
        total_pages = len(probe)
    indices = parse_page_range(page_spec, total_pages)
    if not indices:
        raise ValueError("No valid pages matched that range.")

    ocr_pages = 0
    kept_pages = 0
    done_total = 0
    chunk_size = 5
    max_dim = min(OCR_MAX_DIM, 1350) if len(indices) > 25 else OCR_MAX_DIM
    part_paths: list[Path] = []
    parts_dir = out_pdf_path.parent / "_ocr_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)

    try:
        for chunk_num, chunk_start in enumerate(range(0, len(indices), chunk_size)):
            chunk = indices[chunk_start : chunk_start + chunk_size]
            if cancel_event.is_set():
                raise RuntimeError("Cancelled by user.")

            chunk_doc = fitz.open()
            try:
                if OCR_WORKERS <= 1:
                    with fitz.open(str(pdf_path)) as src_doc:
                        for idx in chunk:
                            if cancel_event.is_set():
                                raise RuntimeError("Cancelled by user.")
                            progress_state["status"] = (
                                f"OCR {done_total + 1}/{len(indices)} "
                                f"(OCR'd: {ocr_pages}, text-kept: {kept_pages})"
                            )
                            page = src_doc.load_page(idx)
                            existing = page.get_text("text").strip()
                            if len(existing) >= 30:
                                chunk_doc.insert_pdf(src_doc, from_page=idx, to_page=idx)
                                kept_pages += 1
                            elif use_cli:
                                img_p = parts_dir / f"_page_{idx}.jpg"
                                out_b = parts_dir / f"_page_ocr_{idx}"
                                try:
                                    pix = _render_pixmap_capped(page, max_dim)
                                    _save_pix_fast_jpg(pix, img_p)
                                    del pix
                                    gen_p = Path(_run_tesseract_cli(img_p, out_b, lang, "pdf", cancel_event=cancel_event))
                                    with fitz.open(str(gen_p)) as one_page_doc:
                                        chunk_doc.insert_pdf(one_page_doc)
                                    gen_p.unlink(missing_ok=True)
                                    ocr_pages += 1
                                except Exception as exc:
                                    if "Cancelled by user" in str(exc):
                                        raise
                                    logger.warning("OCR skipped on page %s (%s); keeping original page", idx + 1, exc)
                                    chunk_doc.insert_pdf(src_doc, from_page=idx, to_page=idx)
                                finally:
                                    img_p.unlink(missing_ok=True)
                            else:
                                kwargs = {"language": lang}
                                if tessdata:
                                    kwargs["tessdata"] = tessdata
                                pix = _render_pixmap_capped(page, max_dim)
                                ocr_bytes = pix.pdfocr_tobytes(**kwargs)
                                del pix
                                with fitz.open("pdf", ocr_bytes) as one_page_doc:
                                    chunk_doc.insert_pdf(one_page_doc)
                                ocr_pages += 1
                            done_total += 1
                else:
                    to_ocr: list[tuple[int, Path, Path]] = []
                    text_kept_set: set[int] = set()
                    with fitz.open(str(pdf_path)) as src_doc:
                        for idx in chunk:
                            if cancel_event.is_set():
                                raise RuntimeError("Cancelled by user.")
                            page = src_doc.load_page(idx)
                            existing = page.get_text("text").strip()
                            if len(existing) >= 30:
                                text_kept_set.add(idx)
                                kept_pages += 1
                                done_total += 1
                            elif use_cli:
                                img_p = parts_dir / f"_page_{idx}.jpg"
                                out_b = parts_dir / f"_page_ocr_{idx}"
                                pix = _render_pixmap_capped(page, max_dim)
                                _save_pix_fast_jpg(pix, img_p)
                                del pix
                                to_ocr.append((idx, img_p, out_b))

                    ocr_pdf_map: dict[int, Path] = {}
                    if use_cli and to_ocr:
                        progress_state["status"] = (
                            f"OCR {done_total}/{len(indices)} "
                            f"(OCR'd: {ocr_pages}, text-kept: {kept_pages})"
                        )

                        def _worker(item: tuple[int, Path, Path]) -> tuple[int, Path | None]:
                            p_idx, img_p, out_b = item
                            try:
                                gen = Path(_run_tesseract_cli(img_p, out_b, lang, "pdf", cancel_event=cancel_event))
                                return p_idx, gen
                            except Exception as exc:
                                if "Cancelled by user" in str(exc):
                                    raise
                                logger.warning("OCR skipped on page %s (%s); keeping original page", p_idx + 1, exc)
                                return p_idx, None
                            finally:
                                img_p.unlink(missing_ok=True)

                        with ThreadPoolExecutor(max_workers=OCR_WORKERS) as pool:
                            futures = [pool.submit(_worker, item) for item in to_ocr]
                            for fut in as_completed(futures):
                                p_idx, gen_path = fut.result()
                                if gen_path is not None:
                                    ocr_pdf_map[p_idx] = gen_path
                                    ocr_pages += 1
                                done_total += 1
                                progress_state["status"] = (
                                    f"OCR {done_total}/{len(indices)} "
                                    f"(OCR'd: {ocr_pages}, text-kept: {kept_pages})"
                                )

                    with fitz.open(str(pdf_path)) as src_doc:
                        for idx in chunk:
                            if idx in text_kept_set:
                                chunk_doc.insert_pdf(src_doc, from_page=idx, to_page=idx)
                            elif use_cli:
                                gen_p = ocr_pdf_map.get(idx)
                                if gen_p and gen_p.is_file():
                                    with fitz.open(str(gen_p)) as one_page_doc:
                                        chunk_doc.insert_pdf(one_page_doc)
                                    gen_p.unlink(missing_ok=True)
                                else:
                                    chunk_doc.insert_pdf(src_doc, from_page=idx, to_page=idx)

                part_path = parts_dir / f"part_{chunk_num:04d}.pdf"
                chunk_doc.save(str(part_path), deflate=True)
                part_paths.append(part_path)
            finally:
                chunk_doc.close()

            try:
                fitz.TOOLS.store_shrink(100)
            except Exception:
                pass
            gc.collect()

        progress_state["status"] = f"Merging {len(part_paths)} chunk(s) into final PDF..."
        if len(part_paths) == 1:
            part_paths[0].replace(out_pdf_path)
        else:
            merged = fitz.open()
            try:
                for i, p in enumerate(part_paths, start=1):
                    with fitz.open(str(p)) as p_doc:
                        merged.insert_pdf(p_doc)
                    p.unlink(missing_ok=True)
                    if i % 4 == 0:
                        try:
                            fitz.TOOLS.store_shrink(100)
                        except Exception:
                            pass
                        gc.collect()
                merged.save(str(out_pdf_path), garbage=0, deflate=True)
            finally:
                merged.close()
    finally:
        shutil.rmtree(parts_dir, ignore_errors=True)

    return total_pages, len(indices), ocr_pages


def _ocr_pdf_to_text_sync(
    pdf_path: Path,
    page_spec: str,
    lang: str,
    cancel_event: asyncio.Event,
    progress_state: dict,
) -> tuple[int, str]:
    if fitz is None:
        raise RuntimeError("PyMuPDF is not installed.")
    tessdata = find_tessdata_dir()
    use_cli = bool(shutil.which("tesseract"))
    with fitz.open(str(pdf_path)) as probe:
        total_pages = len(probe)
    indices = parse_page_range(page_spec, total_pages)
    chunks_out: list[str] = []
    max_dim = min(OCR_MAX_DIM, 1350) if len(indices) > 25 else OCR_MAX_DIM
    tmp_dir = pdf_path.parent / "_ocr_txt_tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_page_img = tmp_dir / "_page.jpg"

    try:
        for chunk_start in range(0, len(indices), 5):
            chunk = indices[chunk_start : chunk_start + 5]
            with fitz.open(str(pdf_path)) as src_doc:
                for offset, idx in enumerate(chunk, start=1):
                    if cancel_event.is_set():
                        raise RuntimeError("Cancelled by user.")
                    pos = chunk_start + offset
                    progress_state["status"] = f"Extracting text {pos}/{len(indices)}"
                    page = src_doc.load_page(idx)
                    txt = page.get_text("text").strip()
                    if len(txt) < 30:
                        try:
                            pix = _render_pixmap_capped(page, max_dim)
                            if use_cli:
                                _save_pix_fast_jpg(pix, tmp_page_img)
                                del pix
                                txt = _run_tesseract_cli(
                                    tmp_page_img,
                                    tmp_page_img,
                                    lang,
                                    "text",
                                    cancel_event=cancel_event,
                                )
                                tmp_page_img.unlink(missing_ok=True)
                            else:
                                kwargs = {"language": lang}
                                if tessdata:
                                    kwargs["tessdata"] = tessdata
                                ocr_bytes = pix.pdfocr_tobytes(**kwargs)
                                del pix
                                with fitz.open("pdf", ocr_bytes) as one_page_doc:
                                    txt = one_page_doc[0].get_text("text").strip()
                        except Exception as page_exc:
                            if "Cancelled by user" in str(page_exc):
                                raise
                            logger.warning("Text OCR failed on page %s: %s", idx + 1, page_exc)
                            txt = ""
                    chunks_out.append(f"--- Page {idx + 1} ---\n{txt}")
            try:
                fitz.TOOLS.store_shrink(100)
            except Exception:
                pass
            gc.collect()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return len(indices), "\n\n".join(chunks_out).strip()


async def _run_ocr_job(
    client: Client,
    reply_fn,
    chat_id: int,
    src_msg: Message,
    kind: str,
    orig_name: str,
    actor_id: int,
    mode: str,
    page_spec: str = "all",
) -> None:
    ok, reason = _is_ocr_available()
    if not ok:
        await reply_fn(f"❌ OCR unavailable: {reason}")
        return

    try:
        target_chat, thread_id = await get_destination(src_msg, actor_id, client=client)
    except LookupError as exc:
        await reply_fn(f"🎯 {exc}")
        return

    if target_chat != chat_id and not await ensure_peer(client, target_chat):
        await reply_fn("❌ The bot cannot access the configured destination.")
        return

    if _OCR_LOCK.locked():
        await reply_fn("⏳ Another OCR job is already running. Please wait.")
        return

    cancel_ev = asyncio.Event()
    _OCR_CANCEL_EVENTS[actor_id] = cancel_ev
    stem = Path(orig_name).stem or "document"
    status_box = StatusBox(
        None,
        reply_fn,
        owner_key=actor_id,
        markup_fn=lambda: InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Cancel", callback_data=f"ocr_cancel:{actor_id}")]]),
    )
    await status_box.update(f"📥 Downloading {orig_name} for OCR...", force=True)
    temp_dir = Path(tempfile.mkdtemp(prefix="waguri-ocr-", dir="/tmp"))
    progress_state = {"status": "", "started": time.monotonic()}

    try:
        async with _OCR_LOCK:
            in_path = temp_dir / orig_name

            async def on_dl(text: str):
                await status_box.update(text)

            dl_progress = _progress_cb(on_dl, f"📥 Downloading {orig_name}")
            downloaded = await client.download_media(src_msg, file_name=str(in_path), progress=dl_progress)
            if not downloaded or not Path(downloaded).is_file():
                raise RuntimeError("Could not download the file from Telegram.")
            src_file = Path(downloaded)

            if mode == "text":
                await status_box.update("🔍 Running OCR to extract selectable text...", force=True)
                if kind == "photo":
                    extracted = await asyncio.to_thread(_ocr_image_to_text_sync, src_file, OCR_LANG)
                    count_label = "image"
                else:
                    progress_state["started"] = time.monotonic()
                    task = asyncio.create_task(
                        asyncio.to_thread(_ocr_pdf_to_text_sync, src_file, page_spec, OCR_LANG, cancel_ev, progress_state)
                    )
                    last_s = ""
                    while not task.done():
                        await asyncio.sleep(3.0)
                        st = progress_state.get("status", "")
                        if st:
                            elapsed = int(time.monotonic() - progress_state["started"])
                            line = f"🔍 {st} • {elapsed}s"
                            if line != last_s:
                                last_s = line
                                await status_box.update(line)
                    p_count, extracted = await task
                    count_label = f"{p_count} page(s)"

                if not extracted:
                    status_box.markup_fn = None
                    await status_box.update("⚠️ No readable text was detected in this file.", force=True)
                    return

                if len(extracted) <= 3500:
                    await safe_execute(
                        client.send_message,
                        chat_id=target_chat,
                        text=f"📝 <b>OCR Text ({html.escape(orig_name)})</b>\n\n<pre>{html.escape(extracted)}</pre>",
                        parse_mode=ParseMode.HTML,
                        message_thread_id=thread_id,
                    )
                else:
                    txt_path = temp_dir / f"{stem}_ocr.txt"
                    txt_path.write_text(extracted, encoding="utf-8")
                    await safe_execute(
                        client.send_document,
                        chat_id=target_chat,
                        document=str(txt_path),
                        caption=f"📝 {stem}_ocr.txt ({count_label})",
                        parse_mode=ParseMode.DISABLED,
                        message_thread_id=thread_id,
                    )
                status_box.markup_fn = None
                await status_box.update(f"✅ OCR text extracted from {orig_name}.", force=True)
                return

            # Default: Searchable PDF with selectable text overlay
            out_pdf = temp_dir / f"{stem}_searchable.pdf"
            await status_box.update("🔍 Inspecting PDF pages for OCR...", force=True)
            if kind == "photo":
                size_bytes = await asyncio.to_thread(_ocr_image_to_pdf_sync, src_file, out_pdf, OCR_LANG)
                summary = f"1 page, {size_bytes / (1024*1024):.2f} MB"
            else:
                progress_state["started"] = time.monotonic()
                task = asyncio.create_task(
                    asyncio.to_thread(
                        _ocr_pdf_to_searchable_sync, src_file, out_pdf, page_spec, OCR_LANG, cancel_ev, progress_state
                    )
                )
                last_s = ""
                while not task.done():
                    await asyncio.sleep(3.0)
                    st = progress_state.get("status", "")
                    if st:
                        elapsed = int(time.monotonic() - progress_state["started"])
                        line = f"🔍 {st} • {elapsed}s"
                        if line != last_s:
                            last_s = line
                            await status_box.update(line)
                _total, done_pages, ocr_done = await task
                size_bytes = out_pdf.stat().st_size
                summary = f"{done_pages} pages ({ocr_done} OCR'd), {size_bytes / (1024*1024):.2f} MB"

            async def on_upload(text: str):
                await status_box.update(text)

            progress = _progress_cb(on_upload, f"⬆️ Uploading {out_pdf.name}")
            await status_box.update(f"⬆️ Uploading searchable PDF ({summary})...", force=True)
            await safe_execute(
                client.send_document,
                chat_id=target_chat,
                document=str(out_pdf),
                caption=f"🔍 {out_pdf.name} — Selectable Text ({summary})",
                parse_mode=ParseMode.DISABLED,
                message_thread_id=thread_id,
                progress=progress,
            )
            status_box.markup_fn = None
            await status_box.update(
                f"✅ Searchable PDF ready: {out_pdf.name} ({summary}).",
                force=True,
            )
    except Exception as exc:  # noqa: BLE001
        status_box.markup_fn = None
        logger.exception("/ocr failed")
        await status_box.update(f"❌ OCR failed: {str(exc)[:600]}", force=True)
    finally:
        _OCR_CANCEL_EVENTS.pop(actor_id, None)
        shutil.rmtree(temp_dir, ignore_errors=True)


@Client.on_message(filters.command("ocr") & authorized_filter())
async def ocr_command(client: Client, message: Message):
    src_msg, kind, orig_name = _find_ocr_source(message)
    if not src_msg:
        await message.reply_text(
            "🔍 Reply to any <b>image/photo</b> or <b>PDF</b> with <code>/ocr</code> to make all text selectable!\n\n"
            "Options:\n"
            "• <code>/ocr</code> — choose Searchable PDF or Plain Text\n"
            "• <code>/ocr pdf</code> (or <code>/ocr 1-10</code>) — create a selectable PDF\n"
            "• <code>/ocr text</code> — extract plain copyable text",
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
        if arg0 in {"text", "txt"}:
            spec = args[1] if len(args) > 1 else "all"
            await _run_ocr_job(client, message.reply_text, message.chat.id, src_msg, kind, orig_name, actor_id, "text", spec)
            return
        if arg0 == "pdf":
            spec = args[1] if len(args) > 1 else "all"
            await _run_ocr_job(client, message.reply_text, message.chat.id, src_msg, kind, orig_name, actor_id, "pdf", spec)
            return
        try:
            parse_page_range(arg0, 999999)
        except ValueError as exc:
            await message.reply_text(str(exc))
            return
        await _run_ocr_job(client, message.reply_text, message.chat.id, src_msg, kind, orig_name, actor_id, "pdf", arg0)
        return

    _prune_pending_ocr()
    token = hashlib.sha256(f"{actor_id}:{src_msg.chat.id}:{src_msg.id}:{time.time()}".encode()).hexdigest()[:12]
    _PENDING_OCR_JOBS[token] = (actor_id, src_msg.chat.id, src_msg.id, f"{kind}|{orig_name}", time.time())
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📄 Searchable PDF (Selectable Text)", callback_data=f"ocr_pick:{token}:pdf")],
            [InlineKeyboardButton("📝 Extract Plain Text", callback_data=f"ocr_pick:{token}:text")],
            [InlineKeyboardButton("🛑 Cancel", callback_data=f"ocr_pick:{token}:cancel")],
        ]
    )
    await message.reply_text(
        f"🔍 <b>OCR Mode for</b> <code>{html.escape(orig_name)}</code>",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


@Client.on_callback_query(authorized_filter() & filters.regex(r"^ocr_pick:"))
async def ocr_picker_callback(client: Client, query: CallbackQuery):
    _, token, choice = query.data.split(":", 2)
    entry = _PENDING_OCR_JOBS.pop(token, None)
    if not entry:
        await query.answer("This picker expired. Run /ocr again.", show_alert=True)
        return
    owner_id, chat_id, msg_id, meta, _ = entry
    if get_actor_id(query) != owner_id:
        await query.answer("Only the requester can choose.", show_alert=True)
        return
    await query.answer()
    if choice == "cancel":
        await query.message.edit_text("🛑 OCR cancelled.")
        return
    kind, orig_name = meta.split("|", 1)
    src_msg = await client.get_messages(chat_id, msg_id)
    if not src_msg:
        await query.message.edit_text("❌ Could not locate the original file.")
        return
    await query.message.delete()

    async def _send_reply(text: str, **kwargs):
        return await client.send_message(chat_id, text, reply_to_message_id=src_msg.id, **kwargs)

    await _run_ocr_job(client, _send_reply, chat_id, src_msg, kind, orig_name, owner_id, choice, "all")


@Client.on_callback_query(authorized_filter() & filters.regex(r"^ocr_cancel:"))
async def ocr_cancel_callback(client: Client, query: CallbackQuery):
    target_uid = int(query.data.split(":", 1)[1])
    if get_actor_id(query) != target_uid:
        await query.answer("Only the requester can cancel.", show_alert=True)
        return
    ev = _OCR_CANCEL_EVENTS.get(target_uid)
    if ev:
        ev.set()
        await query.answer("Cancellation requested.")
    else:
        await query.answer("OCR already finished.")


@Client.on_message(filters.command("ocrstatus") & authorized_filter())
async def ocr_status_command(client: Client, message: Message):
    ok, msg = _is_ocr_available()
    await message.reply_text(
        f"🔍 <b>OCR Status</b>\n\n• <b>Engine:</b> {html.escape(msg)}\n"
        "• <b>Usage:</b> Reply to any image or PDF with <code>/ocr</code>",
        parse_mode=ParseMode.HTML,
    )

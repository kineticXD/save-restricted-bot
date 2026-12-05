"""Groq + Gemini Vision & PDF AI Assistant plugin for Waguri (save-restricted-bot).

Hybrid routing for maximum speed & accuracy:
  - Groq (Llama 4 Scout) for near-instant text & screenshot/image replies
  - Gemini for native PDF reading (with PyMuPDF text fallback for Groq-only setups)
  - Automatic retry + cross-provider fallback if either API hits a temporary error
"""
from __future__ import annotations

import asyncio
import base64
import html
import io
import json
import logging
import mimetypes
import os
import re
import tempfile
import time
from collections import deque
from dataclasses import dataclass, field

from PIL import Image
from pyrogram import Client, enums, filters
from pyrogram.errors import BadRequest, FloodWait, MessageNotModified
from pyrogram.types import Message

from config import GEMINI_API_KEY, GEMINI_MAX_FILE_MB, GEMINI_MODEL, GROQ_API_KEY, GROQ_MODEL
from plugins.helpers import authorized_filter

try:
    import httpx
except Exception:
    httpx = None

try:
    import pymupdf
except Exception:
    try:
        import fitz as pymupdf  # type: ignore[no-redef]
    except Exception:
        pymupdf = None

try:
    from google import genai
    from google.genai import types as genai_types
except Exception:
    genai = None
    genai_types = None

logger = logging.getLogger(__name__)

TELEGRAM_MAX_LENGTH = 4000
MAX_INLINE_BYTES = 18 * 1024 * 1024
MAX_IMAGE_UPLOAD_BYTES = int(1.5 * 1024 * 1024)
MAX_IMAGE_DIM = 2048
STREAM_EDIT_INTERVAL = 0.75
THINKING_BUDGET = int(os.environ.get("GEMINI_THINKING_BUDGET", "0") or 0)
FALLBACK_MODELS = [
    m.strip()
    for m in os.environ.get("GEMINI_FALLBACK_MODELS", "gemini-2.5-flash,gemini-2.0-flash").split(",")
    if m.strip()
]
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"

TEXT_EXTENSIONS = {
    ".txt", ".md", ".csv", ".json", ".py", ".js", ".ts",
    ".html", ".css", ".yaml", ".yml", ".xml", ".log",
}
SUPPORTED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp", "image/gif"}

SYSTEM_INSTRUCTION = """You are a sharp, fast, and thorough AI assistant inside Telegram.
Your core strengths are reading screenshots, photos, and PDF documents directly and following user instructions to the letter.

Strict operating rules:
1. Grounding & Vision/PDF reading:
   - When an image, screenshot, or PDF is attached, read its actual visual/textual content carefully before answering.
   - Never guess or fabricate content from a title or caption alone. If a section is cropped off or too blurry to read, state exactly what is legible and what is cut off or illegible.
   - For dense articles, newspaper clippings, or multi-page PDFs, cite specific headings, paragraphs, figures, or page numbers when relevant.
2. Thorough prompt following:
   - Follow every instruction, constraint, format, tone, and language requested by the user.
   - If the user asks a specific question about a document or screenshot, answer that question directly first, then provide supporting details from the source.
   - If the user sends a screenshot or PDF with no specific question, give a clear, structured breakdown: main thesis/purpose, key points/data, and any notable nuances or takeaways.
3. Formatting for Telegram:
   - Keep formatting clean and scannable (short paragraphs, bullet points, bold key terms).
   - Avoid wide Markdown tables (use bulleted key-value lines instead so they read cleanly on mobile screens).
"""


@dataclass
class _Attachment:
    data: bytes
    mime_type: str
    filename: str = "file"


@dataclass
class _ChatTurn:
    role: str
    text: str
    timestamp: float = field(default_factory=time.time)


class _ConversationMemory:
    def __init__(self, max_turns: int = 10, ttl_seconds: int = 7200) -> None:
        self.max_turns = max_turns
        self.ttl_seconds = ttl_seconds
        self._store: dict[int, deque[_ChatTurn]] = {}

    def _prune(self, chat_id: int) -> None:
        history = self._store.get(chat_id)
        if not history:
            return
        cutoff = time.time() - self.ttl_seconds
        while history and history[0].timestamp < cutoff:
            history.popleft()
        if not history:
            self._store.pop(chat_id, None)

    def get_history(self, chat_id: int) -> list[_ChatTurn]:
        self._prune(chat_id)
        return list(self._store.get(chat_id, ()))

    def append(self, chat_id: int, role: str, text: str) -> None:
        if not text:
            return
        self._prune(chat_id)
        if chat_id not in self._store:
            self._store[chat_id] = deque(maxlen=self.max_turns * 2)
        trimmed = text if len(text) <= 4000 else text[:3997] + "..."
        self._store[chat_id].append(_ChatTurn(role=role, text=trimmed))

    def clear(self, chat_id: int) -> None:
        self._store.pop(chat_id, None)


_MEMORY = _ConversationMemory()
_GEMINI_CLIENT = None
_BOT_IDENTITY_CACHE: dict[int, tuple[int, str | None]] = {}
_LAST_RUN_INFO: dict[str, str] = {"provider": "none", "model": "-", "elapsed": "-", "note": "No AI requests yet"}


def _get_gemini_client():
    global _GEMINI_CLIENT
    if genai is None:
        raise RuntimeError("google-genai is not installed. Rebuild with updated requirements.txt.")
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY is not configured.")
    if _GEMINI_CLIENT is None:
        _GEMINI_CLIENT = genai.Client(api_key=GEMINI_API_KEY)
    return _GEMINI_CLIENT


def strip_bot_mention(text: str, bot_username: str | None) -> str:
    if not text:
        return ""
    cleaned = text
    if bot_username:
        cleaned = re.sub(rf"@{re.escape(bot_username)}\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^\s*/ask(?:@\w+)?\b", "", cleaned, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _convert_tables(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if (
            "|" in line
            and i + 1 < len(lines)
            and re.match(r"^\s*\|?[\s:\-|]+\|\s*$", lines[i + 1])
        ):
            headers = [c.strip() for c in line.strip().strip("|").split("|")]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                row = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                pairs = []
                for idx, val in enumerate(row):
                    if not val:
                        continue
                    label = headers[idx] if idx < len(headers) and headers[idx] else f"Col {idx + 1}"
                    pairs.append(f"**{label}:** {val}")
                if pairs:
                    out.append("• " + " | ".join(pairs))
                i += 1
            out.append("")
            continue
        out.append(line)
        i += 1
    return "\n".join(out)


def markdown_to_telegram_html(text: str) -> str:
    if not text:
        return ""
    text = _convert_tables(text)

    code_blocks: list[str] = []

    def _save_code_block(match: re.Match[str]) -> str:
        lang = (match.group(1) or "").strip()
        code = html.escape(match.group(2).strip("\n"))
        if lang:
            rendered = f'<pre><code class="language-{html.escape(lang)}">{code}</code></pre>'
        else:
            rendered = f"<pre>{code}</pre>"
        code_blocks.append(rendered)
        return f"\x00CODEBLOCK{len(code_blocks) - 1}\x00"

    text = re.sub(r"```([a-zA-Z0-9_+-]*)\n(.*?)```", _save_code_block, text, flags=re.DOTALL)

    inline_codes: list[str] = []

    def _save_inline_code(match: re.Match[str]) -> str:
        inline_codes.append(f"<code>{html.escape(match.group(1))}</code>")
        return f"\x00INLINECODE{len(inline_codes) - 1}\x00"

    text = re.sub(r"`([^`\n]+)`", _save_inline_code, text)

    links: list[str] = []

    def _save_link(match: re.Match[str]) -> str:
        label = html.escape(match.group(1), quote=False)
        url = html.escape(match.group(2), quote=True)
        links.append(f'<a href="{url}">{label}</a>')
        return f"\x00LINK{len(links) - 1}\x00"

    text = re.sub(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", _save_link, text)
    text = html.escape(text, quote=False)
    text = re.sub(r"(?m)^#{1,6}\s+(.+?)$", r"<b>\1</b>", text)
    text = re.sub(r"(?m)^[ \t]*[-*]\s+", "• ", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text, flags=re.DOTALL)
    text = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", text)

    for idx, link_html in enumerate(links):
        text = text.replace(f"\x00LINK{idx}\x00", link_html)
    for idx, snippet in enumerate(inline_codes):
        text = text.replace(f"\x00INLINECODE{idx}\x00", snippet)
    for idx, block in enumerate(code_blocks):
        text = text.replace(f"\x00CODEBLOCK{idx}\x00", block)

    return text.strip()


def split_text_chunks(text: str, max_length: int = TELEGRAM_MAX_LENGTH) -> list[str]:
    if len(text) <= max_length:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_length:
        slice_part = remaining[:max_length]
        split_at = slice_part.rfind("\n\n")
        if split_at < max_length // 3:
            split_at = slice_part.rfind("\n")
        if split_at < max_length // 3:
            split_at = slice_part.rfind(" ")
        if split_at <= 0:
            split_at = max_length
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _normalize_image_bytes(data: bytes, mime_type: str) -> tuple[bytes, str]:
    needs_convert = mime_type not in ("image/jpeg", "image/png", "image/webp")
    needs_shrink = len(data) > MAX_IMAGE_UPLOAD_BYTES
    if not needs_convert and not needs_shrink:
        return data, mime_type

    with Image.open(io.BytesIO(data)) as img:
        if max(img.size) > MAX_IMAGE_DIM:
            img.thumbnail((MAX_IMAGE_DIM, MAX_IMAGE_DIM), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=88, optimize=True)
        return buf.getvalue(), "image/jpeg"


def _extract_pdf_text_sync(pdf_bytes: bytes, max_chars: int = 45000) -> str:
    if pymupdf is None:
        return ""
    parts: list[str] = []
    total = 0
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        for idx, page in enumerate(doc, start=1):
            page_txt = (page.get_text("text") or "").strip()
            if not page_txt:
                continue
            chunk = f"[Page {idx}]\n{page_txt}"
            parts.append(chunk)
            total += len(chunk)
            if total >= max_chars:
                break
    combined = "\n\n".join(parts)
    return combined[:max_chars]


def build_groq_messages(
    prompt: str,
    attachments: list[_Attachment],
    history: list[_ChatTurn],
) -> list[dict]:
    messages: list[dict] = [{"role": "system", "content": SYSTEM_INSTRUCTION}]
    for turn in history:
        messages.append(
            {
                "role": "user" if turn.role == "user" else "assistant",
                "content": turn.text,
            }
        )

    user_content: list[dict] = []
    extra_text_blocks: list[str] = []

    for att in attachments:
        if att.mime_type.startswith("image/"):
            data, mime = _normalize_image_bytes(att.data, att.mime_type)
            b64 = base64.b64encode(data).decode("ascii")
            user_content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                }
            )
        elif att.mime_type == "application/pdf":
            extracted = _extract_pdf_text_sync(att.data)
            if extracted:
                extra_text_blocks.append(f"[Extracted PDF: {att.filename}]\n{extracted}")
            else:
                raise RuntimeError("Scanned/image PDF requires GEMINI_API_KEY (no extractable text).")

    combined_prompt = (
        "\n\n".join(extra_text_blocks) + f"\n\n[User request]\n{prompt}"
        if extra_text_blocks
        else prompt
    )

    if user_content:
        user_content.append({"type": "text", "text": combined_prompt})
        messages.append({"role": "user", "content": user_content})
    else:
        messages.append({"role": "user", "content": combined_prompt})
    return messages


def _stream_groq_sync(
    prompt: str,
    attachments: list[_Attachment],
    history: list[_ChatTurn],
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[tuple[str, str | Exception | None]],
) -> None:
    if httpx is None:
        raise RuntimeError("httpx is not installed.")
    if not GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is not configured.")

    payload = {
        "model": GROQ_MODEL,
        "messages": build_groq_messages(prompt, attachments, history),
        "temperature": 0.3,
        "max_tokens": 4096,
        "stream": True,
    }
    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    with httpx.Client(timeout=60.0) as client:
        with client.stream("POST", GROQ_API_URL, headers=headers, json=payload) as resp:
            if resp.status_code >= 400:
                body = resp.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Groq API {resp.status_code}: {body[:400]}")

            for line in resp.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                raw = line[5:].strip()
                if raw == "[DONE]":
                    break
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                choices = event.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                token = delta.get("content") or ""
                if token:
                    loop.call_soon_threadsafe(queue.put_nowait, ("chunk", token))


def _build_gen_config(include_thinking: bool) -> genai_types.GenerateContentConfig:
    kwargs: dict = {
        "system_instruction": SYSTEM_INSTRUCTION,
        "temperature": 0.3,
        "max_output_tokens": 4096,
    }
    if include_thinking and hasattr(genai_types, "ThinkingConfig"):
        kwargs["thinking_config"] = genai_types.ThinkingConfig(thinking_budget=THINKING_BUDGET)
    return genai_types.GenerateContentConfig(**kwargs)


def _stream_gemini_sync(
    prompt: str,
    attachments: list[_Attachment],
    history: list[_ChatTurn],
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[tuple[str, str | Exception | None]],
) -> None:
    client = _get_gemini_client()
    contents: list[genai_types.Content] = []
    for turn in history:
        role = "user" if turn.role == "user" else "model"
        contents.append(
            genai_types.Content(role=role, parts=[genai_types.Part.from_text(text=turn.text)])
        )

    user_parts: list = []
    uploaded_files: list[str] = []

    try:
        for att in attachments:
            data = att.data
            mime = att.mime_type
            if mime.startswith("image/"):
                data, mime = _normalize_image_bytes(data, mime)

            if len(data) <= MAX_INLINE_BYTES:
                user_parts.append(genai_types.Part.from_bytes(data=data, mime_type=mime))
            else:
                suffix = os.path.splitext(att.filename)[1] or ".bin"
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    tmp.write(data)
                    tmp_path = tmp.name
                try:
                    uploaded = client.files.upload(
                        file=tmp_path,
                        config={"mime_type": mime, "display_name": att.filename},
                    )
                    if uploaded.name:
                        uploaded_files.append(uploaded.name)
                    user_parts.append(uploaded)
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)

        user_parts.append(genai_types.Part.from_text(text=prompt))
        contents.append(genai_types.Content(role="user", parts=user_parts))

        candidate_models: list[str] = []
        for m in [GEMINI_MODEL, *FALLBACK_MODELS]:
            if m and m not in candidate_models:
                candidate_models.append(m)

        last_exc: Exception | None = None
        for idx, model_name in enumerate(candidate_models):
            emitted_any = False
            for attempt in range(2):
                try:
                    use_thinking = attempt == 0
                    try:
                        stream = client.models.generate_content_stream(
                            model=model_name,
                            contents=contents,
                            config=_build_gen_config(include_thinking=use_thinking),
                        )
                        for chunk in stream:
                            part_text = getattr(chunk, "text", None) or ""
                            if part_text:
                                emitted_any = True
                                loop.call_soon_threadsafe(queue.put_nowait, ("chunk", part_text))
                    except Exception as inner_exc:
                        if use_thinking and "thinking" in str(inner_exc).lower() and not emitted_any:
                            stream = client.models.generate_content_stream(
                                model=model_name,
                                contents=contents,
                                config=_build_gen_config(include_thinking=False),
                            )
                            for chunk in stream:
                                part_text = getattr(chunk, "text", None) or ""
                                if part_text:
                                    emitted_any = True
                                    loop.call_soon_threadsafe(queue.put_nowait, ("chunk", part_text))
                        else:
                            raise
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
                    msg = str(exc).lower()
                    is_transient = any(
                        k in msg
                        for k in ("503", "429", "500", "404", "unavailable", "resource_exhausted", "overloaded", "timeout", "not_found")
                    )
                    if emitted_any or not is_transient:
                        raise
                    if attempt == 0 and any(k in msg for k in ("503", "429", "500", "unavailable", "timeout")):
                        logger.warning("Model %s transient error (%s); quick retry...", model_name, exc)
                        time.sleep(1.5)
                        continue
                    break

            if last_exc is None:
                break
            if idx + 1 < len(candidate_models):
                logger.warning("Model %s unavailable (%s); falling back to %s", model_name, last_exc, candidate_models[idx + 1])

        if last_exc is not None:
            raise last_exc
    finally:
        for fname in uploaded_files:
            try:
                client.files.delete(name=fname)
            except Exception:
                pass


def select_providers(attachments: list[_Attachment]) -> list[str]:
    """Choose provider order: Groq first for text/images, Gemini first for PDFs."""
    has_pdf = any(att.mime_type == "application/pdf" for att in attachments)
    providers: list[str] = []
    if has_pdf:
        if GEMINI_API_KEY:
            providers.append("gemini")
        if GROQ_API_KEY:
            providers.append("groq")
    else:
        if GROQ_API_KEY:
            providers.append("groq")
        if GEMINI_API_KEY:
            providers.append("gemini")
    return providers


def _stream_sync(
    prompt: str,
    attachments: list[_Attachment],
    history: list[_ChatTurn],
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[tuple[str, str | Exception | None]],
) -> None:
    providers = select_providers(attachments)
    if not providers:
        loop.call_soon_threadsafe(
            queue.put_nowait,
            ("error", RuntimeError("Set GROQ_API_KEY or GEMINI_API_KEY in environment variables.")),
        )
        return

    last_exc: Exception | None = None
    fallback_note = ""
    for idx, provider in enumerate(providers):
        t0 = time.monotonic()
        try:
            if provider == "groq":
                _stream_groq_sync(prompt, attachments, history, loop, queue)
                _LAST_RUN_INFO.update({
                    "provider": "groq",
                    "model": GROQ_MODEL,
                    "elapsed": f"{time.monotonic() - t0:.2f}s",
                    "note": fallback_note or "ok",
                })
            else:
                _stream_gemini_sync(prompt, attachments, history, loop, queue)
                _LAST_RUN_INFO.update({
                    "provider": "gemini",
                    "model": GEMINI_MODEL,
                    "elapsed": f"{time.monotonic() - t0:.2f}s",
                    "note": fallback_note or "ok",
                })
            loop.call_soon_threadsafe(queue.put_nowait, ("done", None))
            return
        except Exception as exc:
            last_exc = exc
            fallback_note = f"{provider} failed: {str(exc)[:180]}"
            if idx + 1 < len(providers):
                logger.warning("Provider %s failed (%s); falling back to %s", provider, exc, providers[idx + 1])

    loop.call_soon_threadsafe(queue.put_nowait, ("error", last_exc or RuntimeError("AI request failed.")))


async def _get_bot_identity(client: Client) -> tuple[int, str | None]:
    cached = _BOT_IDENTITY_CACHE.get(id(client))
    if cached:
        return cached
    me = await client.get_me()
    ident = (int(me.id), getattr(me, "username", None))
    _BOT_IDENTITY_CACHE[id(client)] = ident
    return ident


async def _download_media_bytes(client: Client, msg: Message, max_bytes: int) -> tuple[list[_Attachment], list[str]]:
    attachments: list[_Attachment] = []
    text_snippets: list[str] = []

    if getattr(msg, "photo", None):
        file_size = getattr(msg.photo, "file_size", 0) or 0
        if file_size > max_bytes:
            raise ValueError(f"Photo exceeds max size ({GEMINI_MAX_FILE_MB} MB).")
        buf = await client.download_media(msg.photo, in_memory=True)
        if buf is not None:
            data = bytes(buf.getvalue()) if hasattr(buf, "getvalue") else bytes(buf)
            attachments.append(_Attachment(data=data, mime_type="image/jpeg", filename="screenshot.jpg"))

    doc = getattr(msg, "document", None)
    if doc:
        filename = getattr(doc, "file_name", None) or "document"
        file_size = getattr(doc, "file_size", 0) or 0
        if file_size > max_bytes:
            raise ValueError(
                f"File '{filename}' is too large ({file_size / (1024 * 1024):.1f} MB). "
                f"Max AI file size is {GEMINI_MAX_FILE_MB} MB."
            )
        mime = (getattr(doc, "mime_type", None) or "").lower()
        if not mime:
            guessed, _ = mimetypes.guess_type(filename)
            mime = (guessed or "").lower()
        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""

        if mime == "application/pdf" or ext == ".pdf":
            buf = await client.download_media(doc, in_memory=True)
            if buf is not None:
                data = bytes(buf.getvalue()) if hasattr(buf, "getvalue") else bytes(buf)
                attachments.append(_Attachment(data=data, mime_type="application/pdf", filename=filename))
        elif mime in SUPPORTED_IMAGE_MIMES or mime.startswith("image/"):
            buf = await client.download_media(doc, in_memory=True)
            if buf is not None:
                data = bytes(buf.getvalue()) if hasattr(buf, "getvalue") else bytes(buf)
                attachments.append(_Attachment(data=data, mime_type=mime or "image/png", filename=filename))
        elif mime.startswith("text/") or ext in TEXT_EXTENSIONS:
            buf = await client.download_media(doc, in_memory=True)
            if buf is not None:
                data = bytes(buf.getvalue()) if hasattr(buf, "getvalue") else bytes(buf)
                decoded = data.decode("utf-8", errors="replace")
                text_snippets.append(f"[Attached file: {filename}]\n{decoded[:30000]}")
        else:
            raise ValueError(
                f"Unsupported file type '{mime or ext or 'unknown'}' ({filename}). "
                "I can read screenshots/images, PDFs, and plain text/code files."
            )

    return attachments, text_snippets


async def _safe_edit(status_msg: Message, text: str, parse_mode: enums.ParseMode) -> None:
    try:
        await status_msg.edit_text(text, parse_mode=parse_mode)
    except MessageNotModified:
        pass
    except FloodWait as fw:
        await asyncio.sleep(min(float(getattr(fw, "value", 2) or 2), 5.0))
    except BadRequest:
        if parse_mode != enums.ParseMode.DISABLED:
            try:
                await status_msg.edit_text(text, parse_mode=enums.ParseMode.DISABLED)
            except Exception:
                pass


async def _finalize_streamed_reply(
    status_msg: Message, original_msg: Message, markdown_text: str
) -> None:
    html_text = markdown_to_telegram_html(markdown_text)
    chunks = split_text_chunks(html_text)
    for idx, chunk in enumerate(chunks):
        try:
            if idx == 0:
                await status_msg.edit_text(chunk, parse_mode=enums.ParseMode.HTML)
            else:
                await original_msg.chat.send_message(chunk, parse_mode=enums.ParseMode.HTML)
        except MessageNotModified:
            pass
        except BadRequest as err:
            logger.warning("HTML finalize failed (%s); falling back to plain text.", err)
            for p_idx, p_chunk in enumerate(split_text_chunks(markdown_text)):
                if idx == 0 and p_idx == 0:
                    await _safe_edit(status_msg, p_chunk, enums.ParseMode.DISABLED)
                else:
                    await original_msg.chat.send_message(p_chunk, parse_mode=enums.ParseMode.DISABLED)
            return


async def _run_ai_request(client: Client, message: Message, bot_username: str | None) -> None:
    if not GROQ_API_KEY and not GEMINI_API_KEY:
        await message.reply_text(
            "No AI key is configured yet. Add GROQ_API_KEY (fastest) or GEMINI_API_KEY in Render and restart.",
            parse_mode=enums.ParseMode.DISABLED,
        )
        return

    raw_text = message.text or message.caption or ""
    user_prompt = strip_bot_mention(raw_text, bot_username)
    max_bytes = GEMINI_MAX_FILE_MB * 1024 * 1024

    status_msg = await message.reply_text("⚡ Reading...", parse_mode=enums.ParseMode.DISABLED)

    attachments: list[_Attachment] = []
    text_snippets: list[str] = []

    try:
        atts, snippets = await _download_media_bytes(client, message, max_bytes)
        attachments.extend(atts)
        text_snippets.extend(snippets)

        replied = getattr(message, "reply_to_message", None)
        if replied:
            r_atts, r_snippets = await _download_media_bytes(client, replied, max_bytes)
            attachments.extend(r_atts)
            text_snippets.extend(r_snippets)
            replied_text = (getattr(replied, "text", None) or getattr(replied, "caption", None) or "").strip()
            if replied_text:
                text_snippets.append(f"[Replied-to message text]\n{replied_text}")
    except ValueError as err:
        await _safe_edit(status_msg, str(err), enums.ParseMode.DISABLED)
        return
    except Exception as err:
        logger.exception("Failed to download Telegram media for /ask: %s", err)
        await _safe_edit(status_msg, "Could not download the attached file from Telegram.", enums.ParseMode.DISABLED)
        return

    if not user_prompt and not attachments and not text_snippets:
        await _safe_edit(
            status_msg,
            "Reply to a screenshot/PDF with `/ask your question` or send a photo/PDF with a prompt.",
            enums.ParseMode.MARKDOWN,
        )
        return

    if not user_prompt:
        user_prompt = (
            "Analyze the attached image(s)/document(s) thoroughly. "
            "Summarize the key points, or answer any questions shown in them."
        )

    full_prompt = (
        "\n\n".join(text_snippets) + f"\n\n[User request]\n{user_prompt}"
        if text_snippets
        else user_prompt
    )

    chat_id = message.chat.id
    history = _MEMORY.get_history(chat_id)
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, str | Exception | None]] = asyncio.Queue()

    stream_task = asyncio.create_task(
        asyncio.to_thread(_stream_sync, full_prompt, attachments, history, loop, queue)
    )

    accumulated: list[str] = []
    last_edit_ts = 0.0
    last_rendered = ""

    try:
        while True:
            kind, payload = await queue.get()
            if kind == "chunk":
                accumulated.append(str(payload))
                now = time.monotonic()
                current_text = "".join(accumulated).strip()
                if (
                    current_text
                    and current_text != last_rendered
                    and (now - last_edit_ts >= STREAM_EDIT_INTERVAL or not last_rendered)
                ):
                    preview = (
                        current_text[: TELEGRAM_MAX_LENGTH - 8] + " ▌"
                        if len(current_text) > TELEGRAM_MAX_LENGTH - 8
                        else current_text + " ▌"
                    )
                    await _safe_edit(status_msg, preview, enums.ParseMode.DISABLED)
                    last_edit_ts = time.monotonic()
                    last_rendered = current_text
            elif kind == "done":
                break
            elif kind == "error":
                raise payload  # type: ignore[misc]
    except Exception as err:
        logger.exception("AI error: %s", err)
        await _safe_edit(status_msg, f"AI request failed: {err}", enums.ParseMode.DISABLED)
        return
    finally:
        if not stream_task.done():
            await stream_task

    final_text = "".join(accumulated).strip() or "I received the input, but the AI returned an empty response."

    mem_note = (
        f"[Attached: {', '.join(a.filename for a in attachments)}] {user_prompt}"
        if attachments
        else user_prompt
    )
    _MEMORY.append(chat_id, "user", mem_note)
    _MEMORY.append(chat_id, "model", final_text)

    await _finalize_streamed_reply(status_msg, message, final_text)


@Client.on_message(filters.command("ask") & authorized_filter())
async def ask_command(client: Client, message: Message) -> None:
    _, bot_username = await _get_bot_identity(client)
    await _run_ai_request(client, message, bot_username)


@Client.on_message(filters.command("aiclear") & authorized_filter())
async def aiclear_command(client: Client, message: Message) -> None:
    _MEMORY.clear(message.chat.id)
    await message.reply_text("AI conversation memory cleared for this chat.")


@Client.on_message(filters.command("aistatus") & authorized_filter())
async def aistatus_command(client: Client, message: Message) -> None:
    groq_state = f"✅ Set (<code>{html.escape(GROQ_MODEL)}</code>)" if GROQ_API_KEY else "❌ Not set"
    gemini_state = f"✅ Set (<code>{html.escape(GEMINI_MODEL)}</code>)" if GEMINI_API_KEY else "❌ Not set"
    status_text = (
        "<b>AI Engine Status</b>\n"
        f"• <b>Groq (fast text/screenshots):</b> {groq_state}\n"
        f"• <b>Gemini (PDFs &amp; fallback):</b> {gemini_state}\n\n"
        "<b>Last Request:</b>\n"
        f"• <b>Provider:</b> <code>{html.escape(_LAST_RUN_INFO['provider'])}</code> "
        f"(<code>{html.escape(_LAST_RUN_INFO['model'])}</code>)\n"
        f"• <b>Time:</b> {_LAST_RUN_INFO['elapsed']}\n"
        f"• <b>Note:</b> <code>{html.escape(_LAST_RUN_INFO['note'])}</code>"
    )
    await message.reply_text(status_text, parse_mode=enums.ParseMode.HTML)


@Client.on_message((filters.text | filters.photo | filters.document) & authorized_filter(), group=1)
async def ai_mention_or_dm_handler(client: Client, message: Message) -> None:
    raw_text = (message.text or message.caption or "").strip()
    if raw_text.startswith("/"):
        return

    bot_id, bot_username = await _get_bot_identity(client)
    chat_type = getattr(message.chat, "type", None)

    if chat_type == enums.ChatType.PRIVATE:
        if raw_text and re.fullmatch(r"https?://t\.me/\S+", raw_text, re.IGNORECASE):
            return
        if not raw_text and not message.photo and not message.document:
            return
        await _run_ai_request(client, message, bot_username)
        return

    mentioned = bool(
        bot_username and re.search(rf"@{re.escape(bot_username)}\b", raw_text, re.IGNORECASE)
    )
    replied_to_bot = bool(
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == bot_id
    )
    if mentioned or replied_to_bot:
        await _run_ai_request(client, message, bot_username)

import unittest
from unittest.mock import patch

import tests.test_igdl  # noqa: F401 - ensures pyrogram stubs are loaded
import pyrogram

for _attr in ("text", "photo", "document"):
    if not hasattr(pyrogram.filters, _attr):
        setattr(pyrogram.filters, _attr, pyrogram.filters.command(["_stub"]))

from plugins.ai_ask import (
    _Attachment,
    _ConversationMemory,
    build_groq_messages,
    markdown_to_telegram_html,
    select_providers,
    split_text_chunks,
    strip_bot_mention,
)


class TestAiAskPlugin(unittest.TestCase):
    def test_strip_bot_mention_and_ask(self):
        self.assertEqual(
            strip_bot_mention("@Wagur1_Restricted_Bot explain this article", "Wagur1_Restricted_Bot"),
            "explain this article",
        )
        self.assertEqual(
            strip_bot_mention("/ask@Wagur1_Restricted_Bot summarize page 2", "Wagur1_Restricted_Bot"),
            "summarize page 2",
        )

    def test_markdown_to_telegram_html(self):
        md = "## Thesis\n**Key:** `A < B` and [Source](https://example.com/?a=1&b=2)"
        out = markdown_to_telegram_html(md)
        self.assertIn("<b>Thesis</b>", out)
        self.assertIn("<b>Key:</b>", out)
        self.assertIn("<code>A &lt; B</code>", out)
        self.assertIn('<a href="https://example.com/?a=1&amp;b=2">Source</a>', out)

    def test_split_text_chunks(self):
        text = ("Line of text.\n\n" * 400).strip()
        chunks = split_text_chunks(text, max_length=4000)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 4000)

    def test_memory_clear(self):
        mem = _ConversationMemory(max_turns=2, ttl_seconds=60)
        mem.append(1, "user", "hi")
        mem.append(1, "model", "hello")
        self.assertEqual(len(mem.get_history(1)), 2)
        mem.clear(1)
        self.assertEqual(mem.get_history(1), [])

    def test_groq_message_building_with_image(self):
        att = _Attachment(data=b"\xff\xd8\xff\xd9", mime_type="image/jpeg", filename="shot.jpg")
        msgs = build_groq_messages("What is this?", [att], [])
        self.assertEqual(msgs[0]["role"], "system")
        self.assertEqual(msgs[1]["role"], "user")
        self.assertEqual(msgs[1]["content"][0]["type"], "image_url")
        self.assertTrue(msgs[1]["content"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(msgs[1]["content"][1]["text"], "What is this?")

    def test_provider_routing_groq_for_images_gemini_for_pdfs(self):
        img = [_Attachment(data=b"abc", mime_type="image/jpeg", filename="shot.jpg")]
        pdf = [_Attachment(data=b"%PDF", mime_type="application/pdf", filename="doc.pdf")]
        with patch("plugins.ai_ask.GROQ_API_KEY", "gsk_test"), patch("plugins.ai_ask.GEMINI_API_KEY", "AIza_test"):
            self.assertEqual(select_providers(img), ["groq", "gemini"])
            self.assertEqual(select_providers(pdf), ["gemini", "groq"])


if __name__ == "__main__":
    unittest.main()

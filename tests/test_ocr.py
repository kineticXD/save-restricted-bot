"""Unit tests for OCR plugin source detection and helpers."""
from __future__ import annotations

import unittest
from unittest.mock import MagicMock

import tests.test_igdl  # noqa: F401 - ensures pyrogram stubs are loaded


class TestOCRPlugin(unittest.TestCase):
    def test_find_ocr_source_photo_and_pdf(self) -> None:
        from plugins.ocr import _find_ocr_source

        # Photo reply
        reply_photo = MagicMock(id=42, photo=MagicMock(), document=None)
        cmd_msg = MagicMock(photo=None, document=None, reply_to_message=reply_photo)
        src, kind, name = _find_ocr_source(cmd_msg)
        self.assertIs(src, reply_photo)
        self.assertEqual(kind, "photo")
        self.assertTrue(name.endswith(".jpg"))

        # Scanned PDF document
        pdf_doc = MagicMock(file_name="article.pdf", mime_type="application/pdf")
        pdf_msg = MagicMock(photo=None, document=pdf_doc, reply_to_message=None)
        src2, kind2, name2 = _find_ocr_source(pdf_msg)
        self.assertIs(src2, pdf_msg)
        self.assertEqual(kind2, "pdf")
        self.assertEqual(name2, "article.pdf")


if __name__ == "__main__":
    unittest.main()

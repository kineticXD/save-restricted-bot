"""Unit tests for EPUB-to-PDF and PDF-to-Image converters."""
from __future__ import annotations

import unittest

import tests.test_igdl  # noqa: F401 - ensures pyrogram stubs are loaded


class TestDocConvert(unittest.TestCase):
    def test_parse_page_range(self) -> None:
        from plugins.doc_convert import parse_page_range

        self.assertEqual(parse_page_range("all", 4), [0, 1, 2, 3])
        self.assertEqual(parse_page_range("1-3,5", 10), [0, 1, 2, 4])
        self.assertEqual(parse_page_range("2", 5), [1])
        self.assertEqual(parse_page_range("1-100", 3), [0, 1, 2])
        with self.assertRaises(ValueError):
            parse_page_range("5-2", 10)
        with self.assertRaises(ValueError):
            parse_page_range("abc", 10)


if __name__ == "__main__":
    unittest.main()

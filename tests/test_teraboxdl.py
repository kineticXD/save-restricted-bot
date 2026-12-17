"""Unit tests for TeraBox downloader."""
from __future__ import annotations

import unittest

import tests.test_igdl  # noqa: F401 - ensures pyrogram stubs are loaded


class TestTeraBoxDownloader(unittest.TestCase):
    def test_validate_terabox_url(self) -> None:
        from plugins.teraboxdl import validate_terabox_url

        self.assertEqual(
            validate_terabox_url("https://1024terabox.com/s/1abcDEF_123"),
            "https://1024terabox.com/s/1abcDEF_123",
        )
        self.assertEqual(
            validate_terabox_url("teraboxapp.com/s/1XYZ"),
            "https://teraboxapp.com/s/1XYZ",
        )
        with self.assertRaises(ValueError):
            validate_terabox_url("https://example.com/s/123")
        with self.assertRaises(ValueError):
            validate_terabox_url("")

    def test_extract_surl(self) -> None:
        from plugins.teraboxdl import extract_surl

        self.assertEqual(extract_surl("https://1024terabox.com/s/1abcDEF_123"), "abcDEF_123")
        self.assertEqual(extract_surl("https://www.terabox.com/wap/share/filelist?surl=1xyz987"), "xyz987")
        self.assertEqual(extract_surl("https://terabox.app/s/plainId"), "plainId")

    def test_normalize_cookie(self) -> None:
        from plugins.teraboxdl import _normalize_cookie

        self.assertEqual(_normalize_cookie("Yabcdef"), "ndus=Yabcdef")
        self.assertEqual(_normalize_cookie("ndus=Yabcdef; lang=en"), "ndus=Yabcdef; lang=en")
        self.assertEqual(_normalize_cookie("   "), "")

    def test_parse_files_from_api_payload(self) -> None:
        from plugins.teraboxdl import _parse_files_from_api_payload

        payload = {
            "errno": 0,
            "list": [
                {"isdir": 1, "server_filename": "Folder", "path": "/Folder"},
                {
                    "isdir": 0,
                    "server_filename": "lecture_01.mp4",
                    "size": 10485760,
                    "dlink": "https://d.terabox.com/file/123",
                    "thumbs": {"url3": "https://t.terabox.com/3.jpg"},
                },
            ],
        }
        files = _parse_files_from_api_payload(payload)
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0]["name"], "lecture_01.mp4")
        self.assertEqual(files[0]["size"], 10485760)
        self.assertEqual(files[0]["dlink"], "https://d.terabox.com/file/123")
        self.assertEqual(files[0]["thumb"], "https://t.terabox.com/3.jpg")


if __name__ == "__main__":
    unittest.main()

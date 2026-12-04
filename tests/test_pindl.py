"""Unit tests for Pinterest downloader and optional /settarget fallback."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import MagicMock, patch

import tests.test_igdl  # noqa: F401 - ensures pyrogram stubs are loaded


class TestPinterestAndOptionalTarget(unittest.TestCase):
    def test_validate_pinterest_url(self) -> None:
        from plugins.pindl import validate_pinterest_url

        self.assertEqual(
            validate_pinterest_url("https://www.pinterest.com/pin/123456789/"),
            "https://www.pinterest.com/pin/123456789/",
        )
        self.assertEqual(
            validate_pinterest_url("pin.it/abcDEF1"),
            "https://pin.it/abcDEF1",
        )
        self.assertEqual(
            validate_pinterest_url("https://in.pinterest.com/pin/987654/"),
            "https://in.pinterest.com/pin/987654/",
        )
        with self.assertRaises(ValueError):
            validate_pinterest_url("https://instagram.com/reel/123")
        with self.assertRaises(ValueError):
            validate_pinterest_url("https://user:pass@pinterest.com/pin/123")

    def test_extract_pinterest_media_from_html(self) -> None:
        from plugins.pindl import _extract_pinterest_media_from_html

        img_html = '''
        <meta property="og:title" content="Aesthetic Desk Setup" />
        <meta property="og:image" content="https://i.pinimg.com/736x/ab/cd/ef/desk.jpg" />
        '''
        title, media = _extract_pinterest_media_from_html(img_html)
        self.assertEqual(title, "Aesthetic Desk Setup")
        self.assertEqual(media[0], ("photo", "https://i.pinimg.com/originals/ab/cd/ef/desk.jpg"))

        vid_html = '''
        <meta property="og:title" content="Pin Video" />
        <script>{"url":"https:\\/\\/v1.pinimg.com\\/videos\\/mc\\/720p\\/test.mp4"}</script>
        '''
        v_title, v_media = _extract_pinterest_media_from_html(vid_html)
        self.assertEqual(v_title, "Pin Video")
        self.assertEqual(v_media[0][0], "video")

    def test_get_destination_falls_back_to_dm_when_no_target_set(self) -> None:
        from plugins.helpers import get_destination

        msg = MagicMock()
        msg.chat = MagicMock(id=7889403389, type="private")
        msg.message_thread_id = None

        with patch("plugins.helpers.get_target", return_value=None):
            chat_id, thread_id = asyncio.run(get_destination(msg, 7889403389))
        self.assertEqual(chat_id, 7889403389)
        self.assertIsNone(thread_id)


if __name__ == "__main__":
    unittest.main()

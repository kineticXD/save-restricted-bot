import unittest

import tests.test_igdl  # noqa: F401  # installs shared pyrogram stubs

from plugins.ytdl import (
    build_youtube_caption,
    is_youtube_playlist_url,
    parse_playlist_range,
)


class TestYouTubePlaylist(unittest.TestCase):
    def test_is_youtube_playlist_url(self):
        self.assertTrue(
            is_youtube_playlist_url("https://www.youtube.com/playlist?list=PL123456")
        )
        self.assertFalse(
            is_youtube_playlist_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123456")
        )
        self.assertFalse(
            is_youtube_playlist_url("https://youtu.be/dQw4w9WgXcQ")
        )

    def test_parse_playlist_range(self):
        self.assertEqual(parse_playlist_range("", 20), (1, 20))
        self.assertEqual(parse_playlist_range("3-10", 20), (3, 10))
        self.assertEqual(parse_playlist_range("5-", 20), (5, 20))
        self.assertEqual(parse_playlist_range("-7", 20), (1, 7))
        self.assertEqual(parse_playlist_range("4", 20), (4, 4))
        self.assertEqual(parse_playlist_range("1-99", 12), (1, 12))
        with self.assertRaises(ValueError):
            parse_playlist_range("10-3", 20)
        with self.assertRaises(ValueError):
            parse_playlist_range("abc", 20)

    def test_build_youtube_caption(self):
        info = {
            "title": "Lecture 01 - Algebra Basics",
            "uploader": "Math Academy",
            "description": "Introduction to linear equations.\n\nPractice sheet below.",
            "webpage_url": "https://www.youtube.com/watch?v=abc123",
        }
        caption = build_youtube_caption(info, index=1, total=12)
        self.assertTrue(caption.startswith("[1/12] Lecture 01 - Algebra Basics"))
        self.assertIn("Channel: Math Academy", caption)
        self.assertIn("Introduction to linear equations.", caption)
        self.assertIn("https://www.youtube.com/watch?v=abc123", caption)
        self.assertLessEqual(len(caption), 1024)

    def test_build_youtube_caption_truncates_long_description(self):
        info = {
            "title": "Long Desc Video",
            "description": "A" * 2000,
            "webpage_url": "https://www.youtube.com/watch?v=xyz789",
        }
        caption = build_youtube_caption(info, index=2, total=5)
        self.assertLessEqual(len(caption), 1024)
        self.assertTrue(caption.startswith("[2/5] Long Desc Video"))


if __name__ == "__main__":
    unittest.main()

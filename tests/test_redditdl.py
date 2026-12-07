"""Unit tests for Reddit video, photo, GIF, and gallery downloader."""
from __future__ import annotations

import unittest

import tests.test_igdl  # noqa: F401 - ensures pyrogram stubs are loaded


class TestRedditDownloader(unittest.TestCase):
    def test_validate_reddit_url(self) -> None:
        from plugins.redditdl import validate_reddit_url

        self.assertEqual(
            validate_reddit_url("https://www.reddit.com/r/python/comments/abc123/cool/"),
            "https://www.reddit.com/r/python/comments/abc123/cool/",
        )
        self.assertEqual(
            validate_reddit_url("redd.it/abc123"),
            "https://redd.it/abc123",
        )
        with self.assertRaises(ValueError):
            validate_reddit_url("https://instagram.com/reel/123")
        with self.assertRaises(ValueError):
            validate_reddit_url("https://user:pass@reddit.com/r/test/comments/1")

    def test_extract_reddit_media_from_json_gallery_and_video(self) -> None:
        from plugins.redditdl import extract_reddit_media_from_json

        gallery_payload = [
            {
                "data": {
                    "children": [
                        {
                            "data": {
                                "title": "My Gallery",
                                "is_gallery": True,
                                "gallery_data": {"items": [{"media_id": "m2"}, {"media_id": "m1"}]},
                                "media_metadata": {
                                    "m1": {"status": "valid", "s": {"u": "https://i.redd.it/one.jpg?a=1&amp;b=2"}},
                                    "m2": {"status": "valid", "s": {"gif": "https://i.redd.it/two.gif"}},
                                },
                            }
                        }
                    ]
                }
            }
        ]
        title, media = extract_reddit_media_from_json(gallery_payload)
        self.assertEqual(title, "My Gallery")
        self.assertEqual(media, [("gif", "https://i.redd.it/two.gif"), ("photo", "https://i.redd.it/one.jpg?a=1&b=2")])

        video_payload = [
            {
                "data": {
                    "children": [
                        {
                            "data": {
                                "title": "Cool Clip",
                                "secure_media": {
                                    "reddit_video": {"fallback_url": "https://v.redd.it/xyz/DASH_720.mp4", "is_gif": False}
                                },
                            }
                        }
                    ]
                }
            }
        ]
        v_title, v_media = extract_reddit_media_from_json(video_payload)
        self.assertEqual(v_title, "Cool Clip")
        self.assertEqual(v_media, [("video", "https://v.redd.it/xyz/DASH_720.mp4")])


if __name__ == "__main__":
    unittest.main()

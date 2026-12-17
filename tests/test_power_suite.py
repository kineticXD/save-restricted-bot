import unittest

import sys
import tests.test_igdl  # noqa: F401  # installs shared pyrogram stubs
class _DF:
    def __and__(self, other): return self
    def __or__(self, other): return self
    def __invert__(self): return self
_pf = sys.modules['pyrogram'].filters
for _attr in ('channel', 'group', 'private', 'text'):
    if not hasattr(_pf, _attr):
        setattr(_pf, _attr, _DF())

from plugins.xdl import extract_status_id, parse_fxtwitter_payload, validate_x_url
from plugins.musicdl import build_music_target
from plugins.directdl import extract_gdrive_file_id
from plugins.media_tools import _parse_timestamp, _srt_to_plain_text
from plugins.automation import apply_name_template, detect_link_command


class TestPowerSuite(unittest.TestCase):
    def test_xdl_url_and_id(self):
        url = validate_x_url("https://x.com/user/status/1234567890123456789?s=20")
        self.assertEqual(extract_status_id(url), "1234567890123456789")
        self.assertEqual(
            extract_status_id("https://twitter.com/jack/status/20"),
            "20",
        )
        with self.assertRaises(ValueError):
            validate_x_url("https://example.com/not-x")

    def test_xdl_parse_fxtwitter(self):
        payload = {
            "tweet": {
                "text": "Hello X!",
                "media": {
                    "all": [
                        {"type": "photo", "url": "https://pbs.twimg.com/media/abc.jpg"},
                        {"type": "video", "url": "https://video.twimg.com/ext_tw_video/1.mp4"},
                    ]
                },
            }
        }
        caption, items = parse_fxtwitter_payload(payload)
        self.assertIn("Hello X!", caption)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0], ("photo", "https://pbs.twimg.com/media/abc.jpg"))
        self.assertEqual(items[1], ("video", "https://video.twimg.com/ext_tw_video/1.mp4"))

    def test_musicdl_target(self):
        self.assertEqual(build_music_target("https://youtu.be/dQw4w9WgXcQ"), "https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual(build_music_target("Blinding Lights"), "ytsearch1:Blinding Lights")

    def test_directdl_gdrive_id(self):
        self.assertEqual(
            extract_gdrive_file_id("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQrStUv/view?usp=sharing"),
            "1AbCdEfGhIjKlMnOpQrStUv",
        )
        self.assertEqual(
            extract_gdrive_file_id("https://drive.google.com/open?id=1AbCdEfGhIjKlMnOpQrStUv"),
            "1AbCdEfGhIjKlMnOpQrStUv",
        )
        self.assertEqual(extract_gdrive_file_id("https://example.com/file.zip"), "")

    def test_media_tools_helpers(self):
        self.assertEqual(_parse_timestamp("01:23"), "01:23")
        self.assertEqual(_parse_timestamp("95"), "95")
        srt = "1\n00:00:01,000 --> 00:00:03,000\nHello world\n\n2\n00:00:04,000 --> 00:00:05,000\nSecond line\n"
        plain = _srt_to_plain_text(srt)
        self.assertEqual(plain, "Hello world\nSecond line")

    def test_automation_template_and_detect(self):
        name = apply_name_template("{index} - {title}{ext}", title="Lecture One", ext=".mp4", index=3)
        self.assertEqual(name, "03 - Lecture One.mp4")

        self.assertEqual(
            detect_link_command("https://x.com/user/status/12345"),
            ("xdl", "https://x.com/user/status/12345"),
        )
        self.assertEqual(
            detect_link_command("https://youtu.be/abc123"),
            ("ytdl", "https://youtu.be/abc123"),
        )
        self.assertEqual(
            detect_link_command("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view"),
            ("gdl", "https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view"),
        )
        self.assertIsNone(detect_link_command("just normal chat text"))


if __name__ == "__main__":
    unittest.main()

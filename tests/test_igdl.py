"""Unit tests for Instagram downloader and web auth hardening."""
from __future__ import annotations

import sys
import types
import unittest


def _stub(name: str, attrs: dict | None = None) -> types.ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    mod = types.ModuleType(name)
    for k, v in (attrs or {}).items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


if "dotenv" not in sys.modules:
    _stub("dotenv", {"load_dotenv": lambda *a, **kw: False})

if "pyrogram" not in sys.modules:
    class _Filter:
        def __and__(self, other):
            return self
        def __or__(self, other):
            return self
        def __invert__(self):
            return self
        def __rand__(self, other):
            return self

    class _Client:
        @staticmethod
        def on_message(*a, **kw):
            return lambda fn: fn
        @staticmethod
        def on_callback_query(*a, **kw):
            return lambda fn: fn

    _filters = types.SimpleNamespace(
        command=lambda *a, **kw: _Filter(),
        regex=lambda *a, **kw: _Filter(),
        user=lambda *a, **kw: _Filter(),
        create=lambda *a, **kw: _Filter(),
        private=_Filter(),
        text=_Filter(),
    )
    _stub("pyrogram", {"Client": _Client, "filters": _filters, "enums": types.SimpleNamespace(ParseMode=types.SimpleNamespace(HTML="html"))})
    _stub("pyrogram.enums", {"ParseMode": types.SimpleNamespace(HTML="html")})
    _stub("pyrogram.errors", {"FloodWait": Exception, "RPCError": Exception, "MessageNotModified": Exception})
    _stub(
        "pyrogram.types",
        {
            "CallbackQuery": object,
            "InlineKeyboardButton": object,
            "InlineKeyboardMarkup": object,
            "InputMediaPhoto": object,
            "InputMediaVideo": object,
            "Message": object,
        },
    )


class TestInstagramDownloader(unittest.TestCase):
    def test_validate_instagram_url(self) -> None:
        from plugins.igdl import validate_instagram_url

        self.assertEqual(
            validate_instagram_url("https://www.instagram.com/reel/ABC123/"),
            "https://www.instagram.com/reel/ABC123/",
        )
        self.assertEqual(
            validate_instagram_url("instagram.com/p/XYZ999/"),
            "https://instagram.com/p/XYZ999/",
        )
        self.assertEqual(
            validate_instagram_url("https://instagr.am/reel/Test1/"),
            "https://instagr.am/reel/Test1/",
        )
        with self.assertRaises(ValueError):
            validate_instagram_url("https://youtube.com/watch?v=123")
        with self.assertRaises(ValueError):
            validate_instagram_url("https://user:pass@instagram.com/reel/123")
        with self.assertRaises(ValueError):
            validate_instagram_url("https://instagram.com/")

    def test_format_selector_and_cookies(self) -> None:
        from plugins.igdl import _format_selector, _is_netscape_cookie_text

        self.assertEqual(_format_selector("audio"), "bestaudio/best")
        self.assertIn("height<=720", _format_selector("720p"))
        self.assertTrue(_is_netscape_cookie_text(b"# Netscape HTTP Cookie File\n"))
        self.assertFalse(_is_netscape_cookie_text(b'{"cookies": []}'))


if __name__ == "__main__":
    unittest.main()

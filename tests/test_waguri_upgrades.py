"""Unit tests for Waguri (save-restricted-bot) upgrades."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage


class WaguriUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.tmpdir.name, "test.sqlite3")
        storage.init_storage()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.tmpdir.cleanup()

    def test_transfer_stats_and_checkpoints(self):
        storage.record_transfer_stats(123, files=3, bytes_transferred=1024 * 1024, failed=1, batches=1)
        storage.record_transfer_stats(123, files=2, bytes_transferred=512 * 1024, failed=0, batches=0)
        stats = storage.get_transfer_stats(123)
        self.assertEqual(stats["total_files"], 5)
        self.assertEqual(stats["total_bytes"], 1536 * 1024)
        self.assertEqual(stats["failed_items"], 1)
        self.assertEqual(stats["total_batches"], 1)

        storage.save_batch_checkpoint(
            123,
            status="paused",
            specs=[{"start_link": "https://t.me/c/1/1", "end_link": "https://t.me/c/1/50", "metadata": {}}],
            last_range_index=0,
            last_message_id=25,
            success_count=20,
            total_count=50,
        )
        cp = storage.get_batch_checkpoint(123)
        self.assertIsNotNone(cp)
        self.assertEqual(cp["status"], "paused")
        self.assertEqual(cp["last_message_id"], 25)
        self.assertEqual(len(cp["specs"]), 1)
        self.assertTrue(storage.clear_batch_checkpoint(123))
        self.assertIsNone(storage.get_batch_checkpoint(123))

    def test_media_filter_preference_validation(self):
        storage.update_preference(123, "media_filter", " Video , Document, video ")
        prefs = storage.get_preferences(123)
        self.assertEqual(prefs["media_filter"], "video,document")

    def test_transfer_split_caption_newline_and_progress_speed(self):
        src = (ROOT / "plugins/transfer.py").read_text(encoding="utf-8")
        self.assertNotIn('f"{source_caption or \'\'}\\\\n\\\\n{pref_caption}"', src)
        self.assertIn("speed_str", src)
        self.assertIn("eta_str", src)
        self.assertIn("except FloodWait as exc:", src)

    def test_save_and_main_wiring_for_pause_resume_filter_and_resetguard(self):
        save_src = (ROOT / "plugins/save.py").read_text(encoding="utf-8")
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        stats_src = (ROOT / "plugins/stats.py").read_text(encoding="utf-8")
        settings_src = (ROOT / "plugins/settings.py").read_text(encoding="utf-8")
        helpers_src = (ROOT / "plugins/helpers.py").read_text(encoding="utf-8")

        self.assertIn("def reset(self)", helpers_src)
        self.assertIn('filters.command("pause")', save_src)
        self.assertIn('filters.command("resume")', save_src)
        self.assertIn('"--only"', save_src)
        self.assertIn('"--skip"', save_src)
        self.assertIn('filters.command("setfilter")', settings_src)
        self.assertIn('filters.command("resetguard")', stats_src)
        for cmd in ('"pause"', '"resume"', '"setfilter"', '"resetguard"'):
            self.assertIn(cmd, main_src)


    def test_execute_batch_job_defines_scan_span_and_batch_header(self):
        save_src = (ROOT / "plugins/save.py").read_text(encoding="utf-8")
        fn_start = save_src.index("async def _execute_batch_job(")
        fn_body = save_src[fn_start:]
        self.assertIn("total_scan_span = sum(", fn_body)
        self.assertIn("def _batch_header()", fn_body)
        self.assertIn("_fmt_size(batch_bytes)", fn_body)
        self.assertLess(fn_body.index("try:"), fn_body.index("await status_msg.update("))


    def test_status_edit_floodwait_backoff_and_first_tick(self):
        save_src = (ROOT / "plugins/save.py").read_text(encoding="utf-8")
        tr_src = (ROOT / "plugins/transfer.py").read_text(encoding="utf-8")
        self.assertIn("_status_cooldowns", save_src)
        self.assertIn('if name == "FloodWait":', save_src)
        self.assertIn('first_tick = state["pct"] == -1', tr_src)


    def test_status_box_replace_now_and_high_speed_config(self):
        save_src = (ROOT / "plugins/save.py").read_text(encoding="utf-8")
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        helpers_src = (ROOT / "plugins/helpers.py").read_text(encoding="utf-8")
        self.assertIn("class StatusBox:", save_src)
        self.assertIn("async def replace_now(", save_src)
        self.assertNotIn('filters.command("progress")', save_src)
        self.assertIn("max_concurrent_transmissions", main_src)
        self.assertIn("MIN_DELAY = 0.3", helpers_src)


    def test_dual_client_copy_message_fast_path_present(self):
        tr_src = (ROOT / "plugins/transfer.py").read_text(encoding="utf-8")
        self.assertIn("def _can_use_server_copy(", tr_src)
        self.assertIn("def _is_dual_copy_skip_error(", tr_src)
        self.assertIn("for client_obj in (sender, reader):", tr_src)
        self.assertIn("_copy_unavailable", tr_src)


    def test_ytdl_addon_wiring_and_deps(self):
        yt_src = (ROOT / "plugins/ytdl.py").read_text(encoding="utf-8")
        req_src = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        dock_src = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        main_src = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn("def is_valid_youtube_url(", yt_src)
        self.assertIn("def resolve_youtube_cookiefile(", yt_src)
        self.assertIn("setytcookies", yt_src)
        self.assertIn('filters.command(["yt", "ytdl"])', yt_src)
        self.assertIn('filters.command("yta")', yt_src)
        self.assertIn("yt-dlp", req_src)
        self.assertIn("ffmpeg", dock_src)
        self.assertIn("nodejs", dock_src)
        self.assertIn('"yt"', main_src)
        self.assertIn('"yta"', main_src)


if __name__ == "__main__":
    unittest.main()

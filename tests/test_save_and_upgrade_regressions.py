"""Regression and upgrade tests for Waguri Part 1 fixes and Part 2 features."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage


class WaguriRegressionAndUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_db = storage.DB_PATH
        storage.DB_PATH = os.path.join(self.tmp.name, "test.sqlite3")
        storage._INITIALIZED_PATHS.clear()
        storage.init_storage()

    def tearDown(self):
        storage.DB_PATH = self.old_db
        self.tmp.cleanup()

    def test_guard_state_history_allowed_users_and_queue(self):
        storage.save_guard_state(2, 1700000000.0, True, 1700020000.0)
        gs = storage.load_guard_state()
        self.assertIsNotNone(gs)
        self.assertEqual(gs["flood_count"], 2)
        self.assertEqual(gs["circuit_open"], 1)

        self.assertFalse(storage.is_already_transferred(1, -100, 42, -200))
        storage.record_transferred_item(1, -100, 42, -200)
        self.assertTrue(storage.is_already_transferred(1, -100, 42, -200))

        storage.add_allowed_user(999)
        self.assertIn(999, storage.list_allowed_users())
        self.assertTrue(storage.remove_allowed_user(999))
        self.assertNotIn(999, storage.list_allowed_users())

        storage.enqueue_batch(1, [{"start_link": "a", "end_link": "b", "metadata": {}}])
        storage.enqueue_batch(1, [{"start_link": "c", "end_link": "d", "metadata": {}}])
        self.assertEqual(len(storage.list_batch_queue(1)), 2)
        first = storage.pop_next_batch(1)
        self.assertEqual(first[0]["start_link"], "a")
        self.assertEqual(storage.clear_batch_queue(1), 1)

    def test_skip_duplicates_preference(self):
        self.assertEqual(storage.get_preferences(7)["skip_duplicates"], 0)
        storage.update_preference(7, "skip_duplicates", True)
        self.assertEqual(storage.get_preferences(7)["skip_duplicates"], 1)

    def test_fastapi_health_and_ready_endpoints(self):
        from fastapi.testclient import TestClient
        from app.web import create_web_app

        app = create_web_app(lambda: "running")
        client = TestClient(app)
        resp = client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["ok"])
        self.assertTrue(resp.json()["bot_ready"])

        ready = client.get("/ready")
        self.assertEqual(ready.status_code, 200)
        self.assertTrue(ready.json()["ready"])

    def test_part1_and_part2_source_contracts(self):
        transfer_src = (ROOT / "plugins/transfer.py").read_text(encoding="utf-8")
        save_src = (ROOT / "plugins/save.py").read_text(encoding="utf-8")
        upload_src = (ROOT / "plugins/upload.py").read_text(encoding="utf-8")
        target_src = (ROOT / "plugins/target.py").read_text(encoding="utf-8")
        ytdl_src = (ROOT / "plugins/ytdl.py").read_text(encoding="utf-8")
        helpers_src = (ROOT / "plugins/helpers.py").read_text(encoding="utf-8")

        self.assertIn("def _thumb_param_name(", transfer_src)
        self.assertNotIn("Render does not", transfer_src)
        self.assertIn("resume_range_index", save_src)
        self.assertIn("album_bytes", save_src)
        self.assertIn("batch_ctrl:", save_src)
        self.assertIn("StatusBox", upload_src)
        self.assertNotIn("Wagur1_Restricted_Bot", target_src)
        self.assertIn("safe_execute", ytdl_src)
        self.assertIn("ytdl_pick:", ytdl_src)
        self.assertIn("MAX_FLOOD_SLEEP", helpers_src)


if __name__ == "__main__":
    unittest.main()

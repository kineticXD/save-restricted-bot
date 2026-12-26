"""SQLite storage for Waguri's destination, preferences, guard state, queue, and history."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Optional

DATA_DIR = os.environ.get("DATA_DIR", "data")
DB_PATH = os.environ.get("DATABASE_PATH", os.path.join(DATA_DIR, "bot.sqlite3"))

DEFAULT_PREFERENCES = {
    "caption_mode": "keep",       # keep | append | replace
    "caption_text": "",
    "thumb_path": "",
    "thumb_mode": "source",       # source | custom | none
    "auto_pin": 0,
    "replace_rules": [],
    "media_filter": "",
    "skip_duplicates": 0,
}

_INITIALIZED_PATHS: set[str] = set()


def _connect():
    parent = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(parent, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 15000")
    connection.execute("PRAGMA journal_mode = WAL")
    return connection


@contextmanager
def _database():
    db = _connect()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _ensure_initialized() -> None:
    abs_path = os.path.abspath(DB_PATH)
    if abs_path not in _INITIALIZED_PATHS:
        init_storage()


def init_storage() -> None:
    abs_path = os.path.abspath(DB_PATH)
    with _database() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS owner_settings (
                owner_id INTEGER PRIMARY KEY,
                target_chat_id INTEGER,
                target_thread_id INTEGER,
                target_title TEXT,
                target_username TEXT,
                updated_at TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS transfer_preferences (
                owner_id INTEGER PRIMARY KEY,
                caption_mode TEXT NOT NULL DEFAULT 'keep',
                caption_text TEXT NOT NULL DEFAULT '',
                thumb_path TEXT NOT NULL DEFAULT '',
                thumb_mode TEXT NOT NULL DEFAULT 'source',
                auto_pin INTEGER NOT NULL DEFAULT 0,
                replace_rules TEXT NOT NULL DEFAULT '[]',
                media_filter TEXT NOT NULL DEFAULT '',
                skip_duplicates INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )"""
        )
        existing_columns = {
            row[1] for row in db.execute("PRAGMA table_info(transfer_preferences)").fetchall()
        }
        if "thumb_mode" not in existing_columns:
            db.execute(
                "ALTER TABLE transfer_preferences ADD COLUMN thumb_mode TEXT NOT NULL DEFAULT 'source'"
            )
        if "media_filter" not in existing_columns:
            db.execute(
                "ALTER TABLE transfer_preferences ADD COLUMN media_filter TEXT NOT NULL DEFAULT ''"
            )
        if "skip_duplicates" not in existing_columns:
            db.execute(
                "ALTER TABLE transfer_preferences ADD COLUMN skip_duplicates INTEGER NOT NULL DEFAULT 0"
            )
        db.execute(
            """CREATE TABLE IF NOT EXISTS transfer_stats (
                owner_id INTEGER PRIMARY KEY,
                total_files INTEGER NOT NULL DEFAULT 0,
                total_bytes INTEGER NOT NULL DEFAULT 0,
                failed_items INTEGER NOT NULL DEFAULT 0,
                total_batches INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS batch_checkpoints (
                owner_id INTEGER PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'active',
                specs_json TEXT NOT NULL DEFAULT '[]',
                last_range_index INTEGER NOT NULL DEFAULT 0,
                last_message_id INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                total_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS guard_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                flood_count INTEGER NOT NULL DEFAULT 0,
                flood_reset_ts REAL NOT NULL DEFAULT 0,
                circuit_open INTEGER NOT NULL DEFAULT 0,
                circuit_until_ts REAL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS transfer_history (
                owner_id INTEGER NOT NULL,
                source_chat_id TEXT NOT NULL,
                source_message_id INTEGER NOT NULL,
                target_chat_id TEXT NOT NULL,
                transferred_at TEXT NOT NULL,
                PRIMARY KEY (owner_id, source_chat_id, source_message_id, target_chat_id)
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS allowed_users (
                user_id INTEGER PRIMARY KEY,
                added_at TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS batch_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER NOT NULL,
                specs_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS broadcast_targets (
                chat_id INTEGER PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                chat_type TEXT NOT NULL DEFAULT 'private',
                enabled INTEGER NOT NULL DEFAULT 1,
                added_at TEXT NOT NULL
            )"""
        )
    _INITIALIZED_PATHS.add(abs_path)


def ping_storage() -> bool:
    try:
        _ensure_initialized()
        with _database() as db:
            db.execute("SELECT 1").fetchone()
        return True
    except Exception:
        return False


def set_target(
    owner_id: int,
    chat_id: int,
    thread_id: Optional[int] = None,
    title: str = "Telegram group",
    username: Optional[str] = None,
) -> None:
    _ensure_initialized()
    with _database() as db:
        db.execute(
            """INSERT INTO owner_settings
               (owner_id, target_chat_id, target_thread_id, target_title,
                target_username, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(owner_id) DO UPDATE SET
                 target_chat_id=excluded.target_chat_id,
                 target_thread_id=excluded.target_thread_id,
                 target_title=excluded.target_title,
                 target_username=excluded.target_username,
                 updated_at=excluded.updated_at""",
            (
                int(owner_id), int(chat_id), int(thread_id) if thread_id else None,
                title or "Telegram group", username,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def get_target(owner_id: int):
    _ensure_initialized()
    with _database() as db:
        row = db.execute(
            "SELECT * FROM owner_settings WHERE owner_id = ?", (int(owner_id),)
        ).fetchone()
    return dict(row) if row and row["target_chat_id"] is not None else None


def clear_target(owner_id: int) -> bool:
    _ensure_initialized()
    with _database() as db:
        cursor = db.execute(
            "DELETE FROM owner_settings WHERE owner_id = ?", (int(owner_id),)
        )
        return cursor.rowcount > 0


def get_preferences(owner_id: int) -> dict:
    """Return persistent transfer preferences, including safe defaults."""
    _ensure_initialized()
    result = dict(DEFAULT_PREFERENCES)
    with _database() as db:
        row = db.execute(
            "SELECT * FROM transfer_preferences WHERE owner_id = ?", (int(owner_id),)
        ).fetchone()
    if not row:
        return result
    data = dict(row)
    result.update({k: data[k] for k in DEFAULT_PREFERENCES if k in data})
    try:
        result["replace_rules"] = json.loads(result.get("replace_rules") or "[]")
    except (TypeError, ValueError):
        result["replace_rules"] = []
    result["auto_pin"] = int(result.get("auto_pin", 0) or 0)
    result["skip_duplicates"] = int(result.get("skip_duplicates", 0) or 0)
    return result


def update_preference(owner_id: int, key: str, value) -> None:
    if key not in DEFAULT_PREFERENCES:
        raise ValueError(f"Unknown transfer preference: {key}")
    _ensure_initialized()
    if key == "caption_mode" and value not in {"keep", "append", "replace"}:
        raise ValueError("caption_mode must be keep, append or replace")
    if key == "thumb_mode" and value not in {"source", "custom", "none"}:
        raise ValueError("thumb_mode must be source, custom or none")
    if key in {"auto_pin", "skip_duplicates"}:
        value = 1 if bool(value) else 0
    if key == "media_filter":
        tokens = [t.strip().lower() for t in str(value or "").split(",") if t.strip()]
        value = ",".join(dict.fromkeys(tokens))
    if key == "replace_rules":
        value = json.dumps(value or [], ensure_ascii=False)
    if value is None:
        value = ""
    with _database() as db:
        db.execute(
            """INSERT INTO transfer_preferences (owner_id, updated_at)
               VALUES (?, ?)
               ON CONFLICT(owner_id) DO UPDATE SET updated_at=excluded.updated_at""",
            (int(owner_id), datetime.now(timezone.utc).isoformat()),
        )
        db.execute(
            f"UPDATE transfer_preferences SET {key} = ?, updated_at = ? WHERE owner_id = ?",
            (value, datetime.now(timezone.utc).isoformat(), int(owner_id)),
        )


def record_transfer_stats(
    owner_id: int,
    files: int = 0,
    bytes_transferred: int = 0,
    failed: int = 0,
    batches: int = 0,
) -> None:
    _ensure_initialized()
    now = datetime.now(timezone.utc).isoformat()
    with _database() as db:
        db.execute(
            """INSERT INTO transfer_stats
               (owner_id, total_files, total_bytes, failed_items, total_batches, updated_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(owner_id) DO UPDATE SET
                 total_files = total_files + excluded.total_files,
                 total_bytes = total_bytes + excluded.total_bytes,
                 failed_items = failed_items + excluded.failed_items,
                 total_batches = total_batches + excluded.total_batches,
                 updated_at = excluded.updated_at""",
            (int(owner_id), int(files), int(bytes_transferred), int(failed), int(batches), now),
        )


def get_transfer_stats(owner_id: int) -> dict:
    _ensure_initialized()
    with _database() as db:
        row = db.execute(
            "SELECT * FROM transfer_stats WHERE owner_id = ?", (int(owner_id),)
        ).fetchone()
    if not row:
        return {
            "total_files": 0,
            "total_bytes": 0,
            "failed_items": 0,
            "total_batches": 0,
            "updated_at": None,
        }
    return dict(row)


def save_batch_checkpoint(
    owner_id: int,
    *,
    status: str,
    specs: list[dict],
    last_range_index: int,
    last_message_id: int,
    success_count: int,
    total_count: int,
) -> None:
    _ensure_initialized()
    now = datetime.now(timezone.utc).isoformat()
    with _database() as db:
        db.execute(
            """INSERT INTO batch_checkpoints
               (owner_id, status, specs_json, last_range_index, last_message_id,
                success_count, total_count, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(owner_id) DO UPDATE SET
                 status = excluded.status,
                 specs_json = excluded.specs_json,
                 last_range_index = excluded.last_range_index,
                 last_message_id = excluded.last_message_id,
                 success_count = excluded.success_count,
                 total_count = excluded.total_count,
                 updated_at = excluded.updated_at""",
            (
                int(owner_id),
                str(status),
                json.dumps(specs, ensure_ascii=False),
                int(last_range_index),
                int(last_message_id),
                int(success_count),
                int(total_count),
                now,
            ),
        )


def get_batch_checkpoint(owner_id: int) -> Optional[dict]:
    _ensure_initialized()
    with _database() as db:
        row = db.execute(
            "SELECT * FROM batch_checkpoints WHERE owner_id = ?", (int(owner_id),)
        ).fetchone()
    if not row:
        return None
    data = dict(row)
    try:
        data["specs"] = json.loads(data.get("specs_json") or "[]")
    except (TypeError, ValueError):
        data["specs"] = []
    return data


def clear_batch_checkpoint(owner_id: int) -> bool:
    _ensure_initialized()
    with _database() as db:
        cur = db.execute("DELETE FROM batch_checkpoints WHERE owner_id = ?", (int(owner_id),))
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# Guard state, transfer deduplication history, allowed users, and batch queue
# ---------------------------------------------------------------------------
def save_guard_state(flood_count: int, flood_reset_ts: float, circuit_open: bool, circuit_until_ts: float | None) -> None:
    _ensure_initialized()
    with _database() as db:
        db.execute(
            """INSERT INTO guard_state(id, flood_count, flood_reset_ts, circuit_open, circuit_until_ts)
               VALUES(1, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                 flood_count=excluded.flood_count,
                 flood_reset_ts=excluded.flood_reset_ts,
                 circuit_open=excluded.circuit_open,
                 circuit_until_ts=excluded.circuit_until_ts""",
            (int(flood_count), float(flood_reset_ts), 1 if circuit_open else 0, circuit_until_ts),
        )


def load_guard_state() -> Optional[dict]:
    _ensure_initialized()
    with _database() as db:
        row = db.execute("SELECT * FROM guard_state WHERE id = 1").fetchone()
    return dict(row) if row else None


def record_transferred_item(owner_id: int, source_chat_id: str | int, source_message_id: int, target_chat_id: str | int) -> None:
    _ensure_initialized()
    with _database() as db:
        db.execute(
            """INSERT OR IGNORE INTO transfer_history
               (owner_id, source_chat_id, source_message_id, target_chat_id, transferred_at)
               VALUES (?, ?, ?, ?, ?)""",
            (int(owner_id), str(source_chat_id), int(source_message_id), str(target_chat_id), datetime.now(timezone.utc).isoformat()),
        )


def is_already_transferred(owner_id: int, source_chat_id: str | int, source_message_id: int, target_chat_id: str | int) -> bool:
    _ensure_initialized()
    with _database() as db:
        row = db.execute(
            """SELECT 1 FROM transfer_history
               WHERE owner_id = ? AND source_chat_id = ? AND source_message_id = ? AND target_chat_id = ?""",
            (int(owner_id), str(source_chat_id), int(source_message_id), str(target_chat_id)),
        ).fetchone()
    return row is not None


def add_allowed_user(user_id: int) -> None:
    _ensure_initialized()
    with _database() as db:
        db.execute(
            "INSERT OR IGNORE INTO allowed_users(user_id, added_at) VALUES(?, ?)",
            (int(user_id), datetime.now(timezone.utc).isoformat()),
        )


def remove_allowed_user(user_id: int) -> bool:
    _ensure_initialized()
    with _database() as db:
        cur = db.execute("DELETE FROM allowed_users WHERE user_id = ?", (int(user_id),))
        return cur.rowcount > 0


def list_allowed_users() -> list[int]:
    _ensure_initialized()
    with _database() as db:
        rows = db.execute("SELECT user_id FROM allowed_users ORDER BY added_at").fetchall()
    return [int(r["user_id"]) for r in rows]


def enqueue_batch(owner_id: int, specs: list[dict]) -> int:
    _ensure_initialized()
    with _database() as db:
        cur = db.execute(
            "INSERT INTO batch_queue(owner_id, specs_json, created_at) VALUES(?, ?, ?)",
            (int(owner_id), json.dumps(specs, ensure_ascii=False), datetime.now(timezone.utc).isoformat()),
        )
        return int(cur.lastrowid or 0)


def pop_next_batch(owner_id: int) -> Optional[list[dict]]:
    _ensure_initialized()
    with _database() as db:
        row = db.execute(
            "SELECT id, specs_json FROM batch_queue WHERE owner_id = ? ORDER BY id ASC LIMIT 1",
            (int(owner_id),),
        ).fetchone()
        if not row:
            return None
        db.execute("DELETE FROM batch_queue WHERE id = ?", (int(row["id"]),))
        return json.loads(row["specs_json"])


def list_batch_queue(owner_id: int) -> list[dict]:
    _ensure_initialized()
    with _database() as db:
        rows = db.execute(
            "SELECT id, specs_json, created_at FROM batch_queue WHERE owner_id = ? ORDER BY id ASC",
            (int(owner_id),),
        ).fetchall()
    return [{"id": r["id"], "specs": json.loads(r["specs_json"]), "created_at": r["created_at"]} for r in rows]


def clear_batch_queue(owner_id: int) -> int:
    _ensure_initialized()
    with _database() as db:
        cur = db.execute("DELETE FROM batch_queue WHERE owner_id = ?", (int(owner_id),))
        return int(cur.rowcount or 0)


def upsert_broadcast_target(chat_id: int, title: str = "", chat_type: str = "private") -> None:
    _ensure_initialized()
    norm_type = str(chat_type or "private").lower()
    if "." in norm_type:
        norm_type = norm_type.split(".")[-1]
    with _database() as db:
        db.execute(
            """INSERT INTO broadcast_targets(chat_id, title, chat_type, enabled, added_at)
               VALUES(?, ?, ?, 1, ?)
               ON CONFLICT(chat_id) DO UPDATE SET
                 title=CASE WHEN excluded.title != '' THEN excluded.title ELSE broadcast_targets.title END,
                 chat_type=excluded.chat_type,
                 enabled=1""",
            (int(chat_id), str(title or "")[:120], norm_type, datetime.now(timezone.utc).isoformat()),
        )


def set_broadcast_target_enabled(chat_id: int, enabled: bool) -> None:
    _ensure_initialized()
    with _database() as db:
        db.execute(
            "UPDATE broadcast_targets SET enabled = ? WHERE chat_id = ?",
            (1 if enabled else 0, int(chat_id)),
        )


def remove_broadcast_target(chat_id: int) -> bool:
    _ensure_initialized()
    with _database() as db:
        cur = db.execute("DELETE FROM broadcast_targets WHERE chat_id = ?", (int(chat_id),))
        return cur.rowcount > 0


def list_broadcast_targets(only_enabled: bool = True, scope: str = "all") -> list[dict]:
    _ensure_initialized()
    clauses = []
    params: list = []
    if only_enabled:
        clauses.append("enabled = 1")
    scope_low = (scope or "all").lower()
    if scope_low == "groups":
        clauses.append("chat_type IN ('group', 'supergroup', 'channel')")
    elif scope_low == "users":
        clauses.append("chat_type = 'private'")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with _database() as db:
        rows = db.execute(
            f"SELECT chat_id, title, chat_type, enabled, added_at FROM broadcast_targets {where} ORDER BY added_at",
            params,
        ).fetchall()
    return [dict(r) for r in rows]

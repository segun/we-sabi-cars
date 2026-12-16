"""A small durable Telegram inbox, shared by the polling workers."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import time
from typing import Any


def queued_update(update: dict[str, Any]) -> dict[str, Any]:
    """Stamp newly enqueued work without changing the caller's update."""
    return {**update, "_enqueued_at": time.time()}


def elapsed_since_enqueue_ms(update: dict[str, Any]) -> int | None:
    """Return elapsed wall time, or None for old work or inconsistent clocks."""
    value = update.get("_enqueued_at")
    current = time.time()
    if type(value) not in (int, float) or not 0 <= value <= current:
        return None
    return round((current - value) * 1000)


@dataclass(frozen=True)
class WorkItem:
    update_id: int
    payload: dict[str, Any] | None
    answer: str | None
    next_part: int


class Inbox:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY, value INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS telegram_inbox (
                update_id INTEGER PRIMARY KEY,
                conversation TEXT NOT NULL,
                payload TEXT,
                state TEXT NOT NULL CHECK(state IN ('pending', 'processing', 'ready', 'sending', 'done')),
                answer TEXT,
                next_part INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS telegram_inbox_work ON telegram_inbox(state, update_id);
        """)
        with self.db:
            # A process interruption must not strand work or lose a prepared reply.
            self.db.execute("UPDATE telegram_inbox SET state='pending' WHERE state='processing'")
            self.db.execute("UPDATE telegram_inbox SET state='ready' WHERE state='sending'")

    def close(self) -> None:
        self.db.close()

    def offset(self) -> int:
        row = self.db.execute("SELECT value FROM bot_state WHERE key='telegram_offset'").fetchone()
        return row[0] if row else 0

    def ingest(self, updates: list[dict[str, Any]]) -> None:
        """Persist each update and its polling checkpoint in the same transaction."""
        with self.db:
            offset = self.offset()
            for update in updates:
                update_id = update.get("update_id")
                if type(update_id) is not int:
                    continue
                message = update.get("message") or {}
                chat = message.get("chat") or {}
                sender = message.get("from") or {}
                conversation = f"{chat.get('id')}:{sender.get('id')}"
                self.db.execute(
                    "INSERT OR IGNORE INTO telegram_inbox(update_id, conversation, payload, state) VALUES (?, ?, ?, 'pending')",
                    (update_id, conversation, json.dumps(queued_update(update), ensure_ascii=False)),
                )
                offset = max(offset, update_id + 1)
            self.db.execute(
                "INSERT INTO bot_state(key, value) VALUES ('telegram_offset', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (offset,),
            )

    def claim(self) -> WorkItem | None:
        """Allow different chats to run concurrently, but preserve each chat's order."""
        with self.db:
            row = self.db.execute("""
                SELECT current.* FROM telegram_inbox AS current
                WHERE current.state IN ('pending', 'ready')
                  AND NOT EXISTS (
                    SELECT 1 FROM telegram_inbox AS busy
                    WHERE busy.conversation = current.conversation
                      AND busy.update_id != current.update_id AND busy.state IN ('processing', 'sending')
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM telegram_inbox AS earlier
                    WHERE earlier.conversation = current.conversation
                      AND earlier.update_id < current.update_id AND earlier.state != 'done'
                  )
                ORDER BY current.update_id LIMIT 1
            """).fetchone()
            if row is None:
                return None
            state = "processing" if row["state"] == "pending" else "sending"
            self.db.execute("UPDATE telegram_inbox SET state=? WHERE update_id=?", (state, row["update_id"]))
            return WorkItem(
                update_id=row["update_id"],
                payload=json.loads(row["payload"]) if row["payload"] else None,
                answer=row["answer"],
                next_part=row["next_part"],
            )

    def prepare(self, update_id: int, answer: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE telegram_inbox SET answer=?, state='ready' WHERE update_id=? AND state='processing'",
                (answer, update_id),
            )

    def part_sent(self, update_id: int, next_part: int) -> None:
        with self.db:
            self.db.execute(
                "UPDATE telegram_inbox SET next_part=? WHERE update_id=? AND state='sending'",
                (next_part, update_id),
            )

    def replace_answer(self, update_id: int, answer: str) -> None:
        with self.db:
            self.db.execute("UPDATE telegram_inbox SET answer=? WHERE update_id=? AND state='sending'",
                            (answer, update_id))

    def retry(self, update_id: int) -> None:
        with self.db:
            self.db.execute("""
                UPDATE telegram_inbox SET state=CASE
                  WHEN state='processing' THEN 'pending' WHEN state='sending' THEN 'ready' ELSE state END
                WHERE update_id=?
            """, (update_id,))

    def finish(self, update_id: int) -> None:
        with self.db:
            # Keep the ID to deduplicate redeliveries; remove the message and answer.
            self.db.execute(
                "UPDATE telegram_inbox SET state='done', payload=NULL, answer=NULL WHERE update_id=?",
                (update_id,),
            )

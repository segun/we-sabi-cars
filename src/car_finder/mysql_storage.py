"""MySQL-backed Telegram inbox and OpenAI Agents conversation sessions."""

import asyncio
import json
from typing import Any

from car_finder.database import Database
from car_finder.sessions import replayable
from car_finder.storage import WorkItem, queued_update


def initialize_inbox_tables(database: Database) -> None:
    """Create inbox tables without touching any pending or in-flight work."""
    if not database.mysql:
        raise ValueError("MySQL inbox tables require a MySQL database")
    with database.transaction(write=True) as q:
        q.execute("""
                CREATE TABLE IF NOT EXISTS bot_state (
                    `key` VARCHAR(64) PRIMARY KEY, value BIGINT NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)
        q.execute("""
                CREATE TABLE IF NOT EXISTS telegram_inbox (
                    update_id BIGINT PRIMARY KEY, conversation VARCHAR(100) NOT NULL,
                    payload LONGTEXT, state VARCHAR(16) NOT NULL, answer LONGTEXT,
                    next_part INT NOT NULL DEFAULT 0,
                    INDEX telegram_inbox_work (state, update_id),
                    INDEX telegram_inbox_conversation (conversation, update_id, state)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """)


class MySQLInbox:
    def __init__(self, database: Database):
        if not database.mysql:
            raise ValueError("MySQLInbox requires a MySQL database")
        self.database = database
        initialize_inbox_tables(database)
        with database.transaction(write=True) as q:
            q.execute("UPDATE telegram_inbox SET state='pending' WHERE state='processing'")
            q.execute("UPDATE telegram_inbox SET state='ready' WHERE state='sending'")

    def close(self) -> None:
        pass  # Connections are closed after each transaction.

    def offset(self) -> int:
        with self.database.transaction() as q:
            row = q.execute("SELECT value FROM bot_state WHERE `key`='telegram_offset'").fetchone()
        return row["value"] if row else 0

    def ingest(self, updates: list[dict[str, Any]]) -> None:
        with self.database.transaction(write=True) as q:
            q.execute("INSERT IGNORE INTO bot_state(`key`, value) VALUES ('telegram_offset', 0)")
            row = q.execute("SELECT value FROM bot_state WHERE `key`='telegram_offset' FOR UPDATE").fetchone()
            offset = row["value"]
            for update in updates:
                update_id = update.get("update_id")
                if type(update_id) is not int:
                    continue
                message = update.get("message") or {}
                chat, sender = message.get("chat") or {}, message.get("from") or {}
                conversation = f"{chat.get('id')}:{sender.get('id')}"
                q.execute("INSERT IGNORE INTO telegram_inbox(update_id, conversation, payload, state) VALUES (?, ?, ?, 'pending')",
                          (update_id, conversation, json.dumps(queued_update(update), ensure_ascii=False)))
                offset = max(offset, update_id + 1)
            q.execute("UPDATE bot_state SET value=? WHERE `key`='telegram_offset'", (offset,))

    def claim(self) -> WorkItem | None:
        with self.database.transaction(write=True) as q:
            row = q.execute("""
                SELECT i.* FROM telegram_inbox AS i
                WHERE i.state IN ('pending', 'ready')
                  AND NOT EXISTS (
                    SELECT 1 FROM telegram_inbox AS busy
                    WHERE busy.conversation = i.conversation
                      AND busy.update_id != i.update_id AND busy.state IN ('processing', 'sending')
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM telegram_inbox AS earlier
                    WHERE earlier.conversation = i.conversation
                      AND earlier.update_id < i.update_id AND earlier.state != 'done'
                  )
                ORDER BY i.update_id LIMIT 1 FOR UPDATE SKIP LOCKED
            """).fetchone()
            if not row:
                return None
            state = "processing" if row["state"] == "pending" else "sending"
            q.execute("UPDATE telegram_inbox SET state=? WHERE update_id=?", (state, row["update_id"]))
            return WorkItem(row["update_id"], json.loads(row["payload"]) if row["payload"] else None,
                            row["answer"], row["next_part"])

    def prepare(self, update_id: int, answer: str) -> None:
        with self.database.transaction(write=True) as q:
            q.execute("UPDATE telegram_inbox SET answer=?, state='ready' WHERE update_id=? AND state='processing'",
                      (answer, update_id))

    def part_sent(self, update_id: int, next_part: int) -> None:
        with self.database.transaction(write=True) as q:
            q.execute("UPDATE telegram_inbox SET next_part=? WHERE update_id=? AND state='sending'", (next_part, update_id))

    def replace_answer(self, update_id: int, answer: str) -> None:
        with self.database.transaction(write=True) as q:
            q.execute("UPDATE telegram_inbox SET answer=? WHERE update_id=? AND state='sending'", (answer, update_id))

    def retry(self, update_id: int) -> None:
        with self.database.transaction(write=True) as q:
            q.execute("""UPDATE telegram_inbox SET state=CASE WHEN state='processing' THEN 'pending'
                      WHEN state='sending' THEN 'ready' ELSE state END WHERE update_id=?""", (update_id,))

    def finish(self, update_id: int) -> None:
        with self.database.transaction(write=True) as q:
            q.execute("UPDATE telegram_inbox SET state='done', payload=NULL, answer=NULL WHERE update_id=?", (update_id,))


def initialize_agent_tables(database: Database) -> None:
    with database.transaction(write=True) as q:
        q.execute("""CREATE TABLE IF NOT EXISTS agent_sessions (
                session_id VARCHAR(191) PRIMARY KEY,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
        q.execute("""CREATE TABLE IF NOT EXISTS agent_messages (
                id BIGINT PRIMARY KEY AUTO_INCREMENT,
                session_id VARCHAR(191) NOT NULL, message_data LONGTEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                INDEX agent_messages_session (session_id, id),
                FOREIGN KEY (session_id) REFERENCES agent_sessions(session_id) ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")


class MySQLSession:
    """Implements the Agents SDK session protocol using the same MySQL database."""

    session_settings = None

    def __init__(self, database: Database, session_id: str):
        self.database = database
        self.session_id = session_id

    async def get_items(self, limit: int | None = None) -> list[dict]:
        def read():
            with self.database.transaction() as q:
                if limit is not None and limit > 0:
                    rows = q.execute("SELECT message_data FROM agent_messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
                                     (self.session_id, limit)).fetchall()[::-1]
                else:
                    rows = q.execute("SELECT message_data FROM agent_messages WHERE session_id=? ORDER BY id",
                                     (self.session_id,)).fetchall()
            return [json.loads(row["message_data"]) for row in rows]
        return await asyncio.to_thread(read)

    async def add_items(self, items: list[dict]) -> None:
        if not items:
            return
        def write():
            with self.database.transaction(write=True) as q:
                q.execute("INSERT IGNORE INTO agent_sessions(session_id) VALUES (?)", (self.session_id,))
                for item in replayable(items):
                    q.execute("INSERT INTO agent_messages(session_id, message_data) VALUES (?, ?)",
                              (self.session_id, json.dumps(item, ensure_ascii=False)))
        await asyncio.to_thread(write)

    async def pop_item(self) -> dict | None:
        def pop():
            with self.database.transaction(write=True) as q:
                row = q.execute("SELECT id, message_data FROM agent_messages WHERE session_id=? ORDER BY id DESC LIMIT 1 FOR UPDATE",
                                (self.session_id,)).fetchone()
                if not row:
                    return None
                q.execute("DELETE FROM agent_messages WHERE id=?", (row["id"],))
                return json.loads(row["message_data"])
        return await asyncio.to_thread(pop)

    async def clear_session(self) -> None:
        def clear():
            with self.database.transaction(write=True) as q:
                q.execute("DELETE FROM agent_sessions WHERE session_id=?", (self.session_id,))
        await asyncio.to_thread(clear)

    def close(self) -> None:
        pass

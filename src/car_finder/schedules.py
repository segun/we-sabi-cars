"""Daily searches, queued durably in the same inbox as Telegram updates."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from car_finder.database import Database
from car_finder.account_links import initialize_links, linked_counterpart, subscription_owner
from car_finder.plans import PLANS, active_plan
from car_finder.subscription_upgrades import active_segment, initialize_subscriptions
from car_finder.storage import queued_update


class Schedules:
    def __init__(self, database: Database, timezone_name: str = "Africa/Lagos", *, require_verified_email: bool = False):
        self.db = database
        initialize_links(database)
        initialize_subscriptions(database)
        self.require_verified_email = require_verified_email
        self.timezone_name = timezone_name
        self.timezone = ZoneInfo(timezone_name)
        with database.transaction(write=True) as q:
            index = ", INDEX schedules_user_enabled (user_id, enabled)" if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS schedules (
                schedule_id VARCHAR(16) PRIMARY KEY, user_id BIGINT NOT NULL, chat_id BIGINT NOT NULL,
                local_time VARCHAR(5) NOT NULL, timezone_name VARCHAR(64) NOT NULL,
                criteria TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
                last_run_day VARCHAR(10), created_at VARCHAR(40) NOT NULL{index}
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS schedules_user_enabled ON schedules(user_id, enabled)")
            q.execute("""CREATE TABLE IF NOT EXISTS schedule_drafts (
                user_id BIGINT PRIMARY KEY, updated_at VARCHAR(40) NOT NULL,
                needs_meridiem INTEGER NOT NULL DEFAULT 0
            )""")
            if database.mysql:
                column = q.execute("""SELECT COUNT(*) AS total FROM information_schema.columns
                    WHERE table_schema=DATABASE() AND table_name='schedule_drafts' AND column_name='needs_meridiem'""").fetchone()["total"]
            else:
                column = any(row["name"] == "needs_meridiem" for row in q.execute("PRAGMA table_info(schedule_drafts)").fetchall())
            if not column:
                q.execute("ALTER TABLE schedule_drafts ADD COLUMN needs_meridiem INTEGER NOT NULL DEFAULT 0")
            q.execute("""CREATE TABLE IF NOT EXISTS schedule_requests (
                request_id VARCHAR(100) PRIMARY KEY, user_id BIGINT NOT NULL,
                schedule_id VARCHAR(16) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS schedule_upgrade_requests (
                user_id BIGINT PRIMARY KEY, request_id VARCHAR(100) NOT NULL,
                request_text TEXT NOT NULL, created_at VARCHAR(40) NOT NULL
            )""")

    def save_upgrade_request(self, user_id: int, request_id: str, text: str) -> None:
        if not text.strip() or len(text) > 3000:
            return
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + " INTO schedule_upgrade_requests(user_id,request_id,request_text,created_at) VALUES (?, ?, ?, ?)",
                      (user_id, request_id, text, datetime.now(timezone.utc).isoformat()))
            q.execute("UPDATE schedule_upgrade_requests SET request_id=?,request_text=?,created_at=? WHERE user_id=?",
                      (request_id, text, datetime.now(timezone.utc).isoformat(), user_id))

    def upgrade_request(self, user_id: int) -> dict | None:
        with self.db.transaction() as q:
            other = linked_counterpart(q, user_id)
            rows = q.execute("SELECT * FROM schedule_upgrade_requests WHERE user_id IN (?, ?)",
                             (user_id, other if other is not None else user_id)).fetchall()
            return dict(max(rows, key=lambda row: row["created_at"])) if rows else None

    def clear_upgrade_request(self, user_id: int, request_id: str) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM schedule_upgrade_requests WHERE user_id=? AND request_id=?", (user_id, request_id))

    def add(self, user_id: int, chat_id: int, local_time: str, criteria: str,
            *, now: datetime | None = None, timezone_name: str | None = None,
            request_id: str | None = None) -> str:
        try:
            parsed = datetime.strptime(local_time, "%H:%M")
            if parsed.strftime("%H:%M") != local_time:
                raise ValueError
        except ValueError as exc:
            raise ValueError("Use a 24-hour time such as 07:30") from exc
        if not criteria.strip() or len(criteria) > 3000:
            raise ValueError("Provide a search description of at most 3,000 characters")
        timezone_name = timezone_name or self.timezone_name
        try:
            if len(timezone_name) > 64:
                raise ValueError
            ZoneInfo(timezone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("Please provide a valid time zone, such as Africa/Lagos") from exc
        schedule_id = uuid.uuid4().hex[:12]
        with self.db.transaction(write=True) as q:
            # Serialise the same user's requests and make Telegram retries idempotent.
            if request_id:
                q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
                existing = q.execute("SELECT schedule_id, user_id FROM schedule_requests WHERE request_id=?",
                                     (request_id,)).fetchone()
                if existing:
                    if existing["user_id"] != user_id:
                        raise ValueError("This scheduling request belongs to a different account")
                    return existing["schedule_id"]
            q.execute("""INSERT INTO schedules(schedule_id, user_id, chat_id, local_time, timezone_name,
                      criteria, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""", (
                schedule_id, user_id, chat_id, local_time, timezone_name,
                criteria.strip(), (now or datetime.now(timezone.utc)).isoformat(),
            ))
            if request_id:
                q.execute("INSERT INTO schedule_requests(request_id, user_id, schedule_id) VALUES (?, ?, ?)",
                          (request_id, user_id, schedule_id))
        return schedule_id

    def for_request(self, user_id: int, request_id: str) -> dict | None:
        with self.db.transaction() as q:
            row = q.execute("""SELECT s.* FROM schedule_requests AS r
                JOIN schedules AS s ON s.schedule_id=r.schedule_id
                WHERE r.user_id=? AND r.request_id=?""", (user_id, request_id)).fetchone()
        return dict(row) if row else None

    def has_draft(self, user_id: int) -> bool:
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT updated_at FROM schedule_drafts WHERE user_id=?", (user_id,)).fetchone()
            if not row:
                return False
            updated = datetime.fromisoformat(row["updated_at"])
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if updated < datetime.now(timezone.utc) - timedelta(hours=24):
                q.execute("DELETE FROM schedule_drafts WHERE user_id=?", (user_id,))
                return False
            return True

    def draft_needs_meridiem(self, user_id: int) -> bool:
        if not self.has_draft(user_id):
            return False
        with self.db.transaction() as q:
            row = q.execute("SELECT needs_meridiem FROM schedule_drafts WHERE user_id=?", (user_id,)).fetchone()
        return bool(row and row["needs_meridiem"])

    def set_draft(self, user_id: int, *, needs_meridiem: bool | None = None) -> None:
        with self.db.transaction(write=True) as q:
            now = datetime.now(timezone.utc).isoformat()
            q.execute(self.db.ignore_insert + " INTO schedule_drafts(user_id, updated_at) VALUES (?, ?)", (user_id, now))
            if needs_meridiem is None:
                q.execute("UPDATE schedule_drafts SET updated_at=? WHERE user_id=?", (now, user_id))
            else:
                q.execute("UPDATE schedule_drafts SET updated_at=?, needs_meridiem=? WHERE user_id=?",
                          (now, int(needs_meridiem), user_id))

    def clear_draft(self, user_id: int) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM schedule_drafts WHERE user_id=?", (user_id,))

    def list_for_user(self, user_id: int) -> list[dict]:
        with self.db.transaction() as q:
            rows = q.execute("SELECT * FROM schedules WHERE user_id=? AND enabled=1 ORDER BY created_at", (user_id,)).fetchall()
        return [dict(row) for row in rows]

    def remove(self, user_id: int, schedule_id: str) -> bool:
        with self.db.transaction(write=True) as q:
            cursor = q.execute("UPDATE schedules SET enabled=0 WHERE user_id=? AND schedule_id=? AND enabled=1",
                               (user_id, schedule_id))
            return cursor.rowcount > 0

    def enqueue_due(self, now: datetime | None = None) -> int:
        now = now or datetime.now(timezone.utc)
        with self.db.transaction() as q:
            ids = [row["schedule_id"] for row in q.execute("SELECT schedule_id FROM schedules WHERE enabled=1").fetchall()]
        queued = 0
        for schedule_id in ids:
            with self.db.transaction(write=True) as q:
                row = q.execute("SELECT * FROM schedules WHERE schedule_id=? AND enabled=1" + self.db.for_update,
                                (schedule_id,)).fetchone()
                if not row:
                    continue
                local = now.astimezone(ZoneInfo(row["timezone_name"]))
                day = local.date().isoformat()
                if row["last_run_day"] == day or local.strftime("%H:%M") < row["local_time"]:
                    continue
                created = datetime.fromisoformat(row["created_at"]).astimezone(ZoneInfo(row["timezone_name"]))
                if created.date() == local.date() and created.strftime("%H:%M") > row["local_time"]:
                    # A newly created 07:00 schedule should not fire at noon today.
                    q.execute("UPDATE schedules SET last_run_day=? WHERE schedule_id=?", (day, schedule_id))
                    continue
                customer = q.execute("SELECT plan_code, plan_expires_at, email, registration_state FROM customers WHERE user_id=?",
                                     (row["user_id"],)).fetchone()
                owner_id = subscription_owner(q, row["user_id"])
                owner = q.execute("SELECT plan_code, plan_expires_at FROM customers WHERE user_id=?", (owner_id,)).fetchone()
                other = linked_counterpart(q, row["user_id"])
                blocked = q.execute("SELECT user_id FROM customer_blocks WHERE user_id IN (?, ?)",
                                    (row["user_id"], other if other is not None else row["user_id"])).fetchone()
                expiry = datetime.fromisoformat(owner["plan_expires_at"]) if owner and owner["plan_expires_at"] else None
                from car_finder.accounts import valid_email
                verified = q.execute("SELECT email_key FROM verified_customer_emails WHERE user_id=?", (row["user_id"],)).fetchone()
                email_ok = (not self.require_verified_email or bool(verified and customer and
                            verified["email_key"] == (customer["email"] or "").strip().casefold() and
                            customer["registration_state"] == "complete"))
                segment = active_segment(q, owner_id, now) if owner else None
                plan = PLANS[segment["plan_code"]] if segment else active_plan(owner["plan_code"], expiry, now) if owner else PLANS["free"]
                eligible = bool(customer and owner and email_ok and valid_email(customer["email"] or "") and
                                plan.scheduled_searches)
                q.execute("UPDATE schedules SET last_run_day=? WHERE schedule_id=?", (day, schedule_id))
                if not eligible or blocked:
                    continue
                digest = hashlib.sha256(f"{schedule_id}:{day}".encode()).digest()
                update_id = -int.from_bytes(digest[:7], "big") - 1
                update = {
                    "update_id": update_id,
                    "message": {"chat": {"id": row["chat_id"], "type": "private"},
                                "from": {"id": row["user_id"]}, "text": row["criteria"]},
                    "_scheduled": {"schedule_id": schedule_id, "local_day": day},
                }
                channel = q.execute("SELECT channel FROM customer_channels WHERE user_id=?", (row["user_id"],)).fetchone()
                if channel and channel["channel"] == "website":
                    update["_channel"] = "website"
                cursor = q.execute(self.db.ignore_insert + " INTO telegram_inbox(update_id, conversation, payload, state) "
                                   "VALUES (?, ?, ?, 'pending')", (
                                       update_id, f"schedule-user:{owner_id}", json.dumps(queued_update(update), ensure_ascii=False),
                                   ))
                queued += int(cursor.rowcount > 0)
        return queued

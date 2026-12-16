"""Read-only payment history, support messages and operator dashboard."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import uuid

from car_finder.accounts import Accounts
from car_finder.database import Database
from car_finder.payments import initialize_payments
from car_finder.plans import PLANS, active_plan
from car_finder.subscription_upgrades import active_segment


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Management:
    def __init__(self, database: Database):
        self.db = database
        self.accounts = Accounts(database)
        initialize_payments(database)
        with database.transaction(write=True) as q:
            support_indexes = (", INDEX support_user_time (user_id, created_at), "
                               "INDEX support_unread (direction, read_at)") if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS support_messages (
                message_id VARCHAR(36) PRIMARY KEY, user_id BIGINT NOT NULL,
                request_id VARCHAR(100) UNIQUE, direction VARCHAR(10) NOT NULL,
                body TEXT NOT NULL, status VARCHAR(20) NOT NULL,
                created_at VARCHAR(40) NOT NULL, read_at VARCHAR(40), error_code VARCHAR(40){support_indexes}
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS support_user_time ON support_messages(user_id, created_at)")
                q.execute("CREATE INDEX IF NOT EXISTS support_unread ON support_messages(direction, read_at)")

    def payments(self) -> list[dict]:
        with self.db.transaction() as q:
            rows = q.execute("""SELECT p.reference,p.user_id,p.environment,p.code,p.kind,p.amount,p.status,
                p.paid_at,p.created_at,p.payment_id,p.charged_amount,p.charged_currency,p.fee_usd,c.full_name
                FROM bachs_orders p JOIN customers c ON c.user_id=p.user_id WHERE p.status!='quoted'
                ORDER BY CASE WHEN p.status IN ('review','uncertain') THEN 0 ELSE 1 END, p.created_at DESC
                LIMIT 300""").fetchall()
        return [dict(row) for row in rows]

    def receive_message(self, user_id: int, body: str, request_id: str) -> None:
        body = body.strip()
        if not body or len(body) > 3000:
            raise ValueError("Write a message of up to 3,000 characters")
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + " INTO support_messages(message_id,user_id,request_id,direction,body,status,created_at) "
                      "VALUES (?, ?, ?, 'in', ?, 'received', ?)", (str(uuid.uuid4()), user_id, request_id, body, _now()))

    def outbound_message(self, user_id: int, body: str) -> tuple[str, int]:
        body = body.strip()
        if not body or len(body.encode("utf-16-le")) // 2 > 3900:
            raise ValueError("Write a message of up to 3,900 characters")
        message_id = str(uuid.uuid4())
        with self.db.transaction(write=True) as q:
            customer = q.execute("SELECT chat_id FROM customers WHERE user_id=?", (user_id,)).fetchone()
            if not customer:
                raise ValueError("Account not found")
            q.execute("INSERT INTO support_messages(message_id,user_id,direction,body,status,created_at) "
                      "VALUES (?, ?, 'out', ?, 'sending', ?)", (message_id, user_id, body, _now()))
        return message_id, customer["chat_id"]

    def finish_outbound(self, message_id: str, *, success: bool, error: str = "") -> None:
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE support_messages SET status=?, error_code=? WHERE message_id=? AND direction='out'",
                      ("sent" if success else "failed", error[:40] or None, message_id))

    def mark_messages_read(self, user_id: int) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE support_messages SET read_at=? WHERE user_id=? AND direction='in' AND read_at IS NULL", (_now(), user_id))

    def messages(self, user_id: int | None = None) -> list[dict]:
        with self.db.transaction() as q:
            sql = """SELECT m.*, c.full_name FROM support_messages m
                     JOIN customers c ON c.user_id=m.user_id"""
            rows = q.execute(sql + (" WHERE m.user_id=?" if user_id is not None else "") +
                             " ORDER BY m.created_at DESC LIMIT 300", (user_id,) if user_id is not None else ()).fetchall()
        return [dict(row) for row in rows]

    def dashboard(self) -> dict:
        with self.db.transaction() as q:
            users = q.execute("""SELECT c.*, b.user_id AS blocked, COALESCE(ch.channel, 'telegram') AS channel,
                                  l.telegram_user_id AS linked_telegram_id, lt.website_user_id AS linked_website_id,
                                  owner.plan_code AS linked_plan_code, owner.plan_expires_at AS linked_plan_expires_at,
                                  bo.user_id AS linked_telegram_blocked, bw.user_id AS linked_website_blocked
                                  FROM customers c LEFT JOIN customer_blocks b ON b.user_id=c.user_id
                                  LEFT JOIN customer_channels ch ON ch.user_id=c.user_id
                                  LEFT JOIN customer_identity_links l ON l.website_user_id=c.user_id
                                  LEFT JOIN customer_identity_links lt ON lt.telegram_user_id=c.user_id
                                  LEFT JOIN customers owner ON owner.user_id=l.telegram_user_id
                                  LEFT JOIN customer_blocks bo ON bo.user_id=l.telegram_user_id
                                  LEFT JOIN customer_blocks bw ON bw.user_id=lt.website_user_id
                                  ORDER BY c.created_at DESC""").fetchall()
            stats = q.execute("""SELECT user_id, COUNT(*) AS runs, SUM(input_tokens) AS input_tokens,
                SUM(cached_input_tokens) AS cached_tokens, SUM(cache_write_tokens) AS cache_write_tokens,
                SUM(output_tokens) AS output_tokens,
                SUM(web_search_calls) AS web_search_calls, COUNT(estimated_usd) AS priced_runs,
                COALESCE(SUM(CAST(estimated_usd AS DECIMAL(30, 8))), 0) AS estimated_usd
                FROM usage_events GROUP BY user_id""").fetchall()
            reported = q.execute("SELECT COUNT(*) AS total FROM bachs_orders WHERE status IN ('review','uncertain')").fetchone()["total"]
            unread = q.execute("SELECT COUNT(*) AS total FROM support_messages WHERE direction='in' AND read_at IS NULL").fetchone()["total"]
            now = datetime.now(timezone.utc)
            active_segments = {row["user_id"]: active_segment(q, row["linked_telegram_id"] or row["user_id"], now)
                               for row in users}
        by_user = {row["user_id"]: dict(row) for row in stats}
        totals = {"input_tokens": 0, "cached_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0, "runs": 0,
                  "web_search_calls": 0, "unpriced_runs": 0}
        total_cost = Decimal(0)
        result = []
        for row in users:
            user = dict(row)
            if user["linked_plan_code"] is not None:
                user["plan_code"] = user["linked_plan_code"]
                user["plan_expires_at"] = user["linked_plan_expires_at"]
            user["linked_user_id"] = user["linked_telegram_id"] or user["linked_website_id"]
            usage = by_user.pop(user["user_id"], {})
            for key in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "runs", "web_search_calls"):
                user[key] = int(usage.get(key) or 0)
                totals[key] += user[key]
            user["unpriced_runs"] = user["runs"] - int(usage.get("priced_runs") or 0)
            totals["unpriced_runs"] += user["unpriced_runs"]
            cost = Decimal(str(usage.get("estimated_usd") or 0))
            total_cost += cost
            user["estimated_usd"] = str(cost)
            expiry = datetime.fromisoformat(user["plan_expires_at"]) if user["plan_expires_at"] else None
            segment = active_segments[user["user_id"]]
            if segment:
                user["plan_code"] = segment["plan_code"]
                user["plan_expires_at"] = segment["ends_at"]
            user["active_plan"] = (PLANS[segment["plan_code"]] if segment else active_plan(user["plan_code"], expiry)).name
            user["blocked"] = bool(user["blocked"] or user["linked_telegram_blocked"] or user["linked_website_blocked"])
            result.append(user)
        # Usage can survive an account removal; keep it in global totals.
        for usage in by_user.values():
            for key in ("input_tokens", "cached_tokens", "cache_write_tokens", "output_tokens", "runs", "web_search_calls"):
                totals[key] += int(usage.get(key) or 0)
            totals["unpriced_runs"] += int(usage["runs"]) - int(usage["priced_runs"])
            total_cost += Decimal(str(usage.get("estimated_usd") or 0))
        totals["estimated_usd"] = str(total_cost)
        return {"totals": totals, "users": result, "reported_payments": reported, "unread_messages": unread}

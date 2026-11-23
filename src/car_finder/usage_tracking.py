"""Associate usage with a customer's searches without rewriting historic usage."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import uuid

from car_finder.database import Database


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class UsageTracking:
    def __init__(self, database: Database):
        self.db = database
        with database.transaction(write=True) as q:
            index = ", INDEX usage_search_user (user_id, started_at)" if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS usage_searches (
                search_id VARCHAR(80) PRIMARY KEY, user_id BIGINT NOT NULL,
                kind VARCHAR(24) NOT NULL, schedule_id VARCHAR(16), scheduled_day VARCHAR(10),
                summary VARCHAR(300) NOT NULL, started_at VARCHAR(40) NOT NULL, ended_at VARCHAR(40){index}
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS usage_active_searches (
                user_id BIGINT NOT NULL, kind VARCHAR(24) NOT NULL, search_id VARCHAR(80) NOT NULL,
                PRIMARY KEY (user_id, kind)
            )""")
            index = ", INDEX usage_attribution_search (search_id)" if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS usage_attributions (
                event_id VARCHAR(36) PRIMARY KEY, search_id VARCHAR(80) NOT NULL{index}
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS usage_search_user ON usage_searches(user_id, started_at)")
                q.execute("CREATE INDEX IF NOT EXISTS usage_attribution_search ON usage_attributions(search_id)")

    def active(self, user_id: int, kind: str, summary: str, *, reuse: bool = True) -> str:
        if kind not in {"manual", "schedule_setup"}:
            raise ValueError("Invalid active search type")
        with self.db.transaction(write=True) as q:
            user = q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            if not user:
                raise ValueError("Account not found")
            row = q.execute("SELECT search_id FROM usage_active_searches WHERE user_id=? AND kind=?",
                            (user_id, kind)).fetchone()
            if row and reuse:
                return row["search_id"]
            now, search_id = _now(), str(uuid.uuid4())
            if row:
                q.execute("UPDATE usage_searches SET ended_at=? WHERE search_id=? AND ended_at IS NULL",
                          (now, row["search_id"]))
            q.execute("INSERT INTO usage_searches(search_id, user_id, kind, summary, started_at) VALUES (?, ?, ?, ?, ?)",
                      (search_id, user_id, kind, summary.strip()[:300], now))
            q.execute(self.db.ignore_insert + " INTO usage_active_searches(user_id, kind, search_id) VALUES (?, ?, ?)",
                      (user_id, kind, search_id))
            q.execute("UPDATE usage_active_searches SET search_id=? WHERE user_id=? AND kind=?",
                      (search_id, user_id, kind))
            return search_id

    def scheduled_run(self, user_id: int, schedule_id: str, local_day: str, summary: str) -> str:
        # One stable group per schedule and local day, including retried agent runs.
        search_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"car-finder:{user_id}:{schedule_id}:{local_day}"))
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + " INTO usage_searches(search_id, user_id, kind, schedule_id, scheduled_day, "
                      "summary, started_at) VALUES (?, ?, 'scheduled', ?, ?, ?, ?)",
                      (search_id, user_id, schedule_id, local_day, summary.strip()[:300], _now()))
        return search_id

    def clear_active(self, user_id: int, kind: str, *, schedule_id: str | None = None) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            row = q.execute("SELECT search_id FROM usage_active_searches WHERE user_id=? AND kind=?",
                            (user_id, kind)).fetchone()
            if row:
                q.execute("UPDATE usage_searches SET ended_at=?, schedule_id=COALESCE(?, schedule_id) "
                          "WHERE search_id=? AND user_id=?", (_now(), schedule_id, row["search_id"], user_id))
                q.execute("DELETE FROM usage_active_searches WHERE user_id=? AND kind=?", (user_id, kind))

    def breakdown(self, user_id: int | None = None, *, limit: int = 500) -> list[dict]:
        if not 1 <= limit <= 1000:
            raise ValueError("Invalid usage limit")
        where = "WHERE e.user_id=?" if user_id is not None else ""
        # Bind the wildcard: PyMySQL treats literal percent signs in SQL as
        # format specifiers when the query also has parameters.
        patterns = ("telegram:-%", "telegram:-%")
        parameters = (*patterns, user_id, limit) if user_id is not None else (*patterns, limit)
        with self.db.transaction() as q:
            rows = q.execute(f"""WITH tagged AS (
                SELECT e.user_id, e.occurred_at, e.input_tokens, e.cached_input_tokens, e.output_tokens,
                       e.web_search_calls, e.estimated_usd,
                       CASE WHEN s.search_id IS NOT NULL THEN s.search_id
                            WHEN e.request_id LIKE ? THEN e.request_id
                            WHEN SUBSTR(e.outcome, 1, 9)='schedule_' THEN 'legacy_schedule_setup'
                            ELSE 'legacy_unknown' END AS group_id,
                       CASE WHEN s.search_id IS NOT NULL THEN s.kind
                            WHEN e.request_id LIKE ? THEN 'legacy_scheduled'
                            WHEN SUBSTR(e.outcome, 1, 9)='schedule_' THEN 'legacy_schedule_setup'
                            ELSE 'legacy_unknown' END AS kind,
                       s.schedule_id, s.scheduled_day, s.summary
                FROM usage_events e
                LEFT JOIN usage_attributions a ON a.event_id=e.event_id
                LEFT JOIN usage_searches s ON s.search_id=a.search_id AND s.user_id=e.user_id
                {where}
            )
            SELECT user_id, group_id, kind, schedule_id, scheduled_day, summary,
                   MIN(occurred_at) AS first_used_at, MAX(occurred_at) AS last_used_at,
                   COUNT(*) AS runs, SUM(input_tokens) AS input_tokens,
                   SUM(cached_input_tokens) AS cached_tokens, SUM(output_tokens) AS output_tokens,
                   SUM(web_search_calls) AS web_search_calls, COUNT(estimated_usd) AS priced_runs,
                   COALESCE(SUM(CAST(estimated_usd AS DECIMAL(30, 8))), 0) AS estimated_usd
            FROM tagged
            GROUP BY user_id, group_id, kind, schedule_id, scheduled_day, summary
            ORDER BY last_used_at DESC LIMIT ?""", parameters).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for key in ("runs", "input_tokens", "cached_tokens", "output_tokens", "web_search_calls"):
                item[key] = int(item[key] or 0)
            item["unpriced_runs"] = item["runs"] - int(item.pop("priced_runs") or 0)
            item["estimated_usd"] = str(Decimal(str(item["estimated_usd"] or 0)))
            result.append(item)
        return result

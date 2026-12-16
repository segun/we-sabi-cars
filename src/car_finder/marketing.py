"""First-party campaign attribution, conversion events, and ad-spend reporting.

An anonymous, opaque visit token carries campaign context across the website
and Telegram. A conversion uses the last linked tagged visit within seven days.
No search text, VIN, email address, or payment credentials are stored here.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import re
from zoneinfo import ZoneInfo

from car_finder.account_links import initialize_links, linked_counterpart
from car_finder.database import Database
from car_finder.subscription_upgrades import initialize_subscriptions

WINDOW = timedelta(days=7)
TOKEN = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
CAMPAIGN_FIELDS = ("source", "medium", "campaign", "content")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _time(value: datetime | None = None) -> datetime:
    value = value or _now()
    if value.tzinfo is None:
        raise ValueError("A timezone is required")
    return value.astimezone(timezone.utc)


def _label(value: object, *, required: bool = False) -> str:
    if not isinstance(value, str):
        if required:
            raise ValueError("Enter a campaign source")
        return ""
    value = re.sub(r"[^a-z0-9._-]+", "_", value.strip().casefold()).strip("_")[:100]
    if required and not value:
        raise ValueError("Enter a campaign source")
    return value


def _token_hash(token: object) -> str:
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("Invalid campaign visit")
    return sha256(token.encode("ascii")).hexdigest()


def _event_key(kind: str, reference: str) -> str:
    if kind == "renewal":
        kind = "purchase"
    return kind + ":" + sha256(reference.encode("utf-8")).hexdigest()


def _number(value: object, name: str) -> int:
    if type(value) is not int or not 0 <= value <= 1_000_000_000:
        raise ValueError(f"Enter a valid {name}")
    return value


class Marketing:
    def __init__(self, database: Database, timezone_name: str = "Africa/Lagos"):
        self.db = database
        self.timezone = ZoneInfo(timezone_name)
        initialize_links(database)
        initialize_subscriptions(database)
        with database.transaction(write=True) as q:
            indexes = (", INDEX marketing_visit_user_time (user_id, landed_at), "
                       "INDEX marketing_visit_time (landed_at)") if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS marketing_visits (
                visit_hash VARCHAR(64) PRIMARY KEY, user_id BIGINT,
                source VARCHAR(100) NOT NULL, medium VARCHAR(100) NOT NULL,
                campaign VARCHAR(100) NOT NULL, content VARCHAR(100) NOT NULL,
                landed_at VARCHAR(40) NOT NULL, landing_path VARCHAR(16) NOT NULL,
                fbclid VARCHAR(512) NOT NULL, ttclid VARCHAR(512) NOT NULL,
                sccid VARCHAR(512) NOT NULL, client_ip VARCHAR(45) NOT NULL,
                user_agent VARCHAR(512) NOT NULL{indexes}
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS marketing_registration_candidates (
                user_id BIGINT PRIMARY KEY
            )""")
            indexes = (", INDEX marketing_event_time (occurred_at), "
                       "INDEX marketing_event_user (user_id, kind)") if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS marketing_events (
                event_id VARCHAR(100) PRIMARY KEY, user_id BIGINT NOT NULL,
                kind VARCHAR(24) NOT NULL, channel VARCHAR(20) NOT NULL,
                occurred_at VARCHAR(40) NOT NULL, visit_hash VARCHAR(64),
                currency VARCHAR(8) NOT NULL, amount VARCHAR(32) NOT NULL,
                reversed INTEGER NOT NULL DEFAULT 0{indexes}
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS marketing_spend (
                spend_id VARCHAR(64) PRIMARY KEY, spend_date VARCHAR(10) NOT NULL,
                source VARCHAR(100) NOT NULL, medium VARCHAR(100) NOT NULL,
                campaign VARCHAR(100) NOT NULL, content VARCHAR(100) NOT NULL,
                currency VARCHAR(8) NOT NULL, amount VARCHAR(32) NOT NULL,
                impressions BIGINT NOT NULL, clicks BIGINT NOT NULL,
                updated_at VARCHAR(40) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS marketing_exports (
                event_id VARCHAR(100) PRIMARY KEY, platform VARCHAR(16) NOT NULL,
                status VARCHAR(16) NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at VARCHAR(40) NOT NULL, lease_until VARCHAR(40),
                last_error VARCHAR(40) NOT NULL DEFAULT '', updated_at VARCHAR(40) NOT NULL
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS marketing_visit_user_time ON marketing_visits(user_id, landed_at)")
                q.execute("CREATE INDEX IF NOT EXISTS marketing_visit_time ON marketing_visits(landed_at)")
                q.execute("CREATE INDEX IF NOT EXISTS marketing_event_time ON marketing_events(occurred_at)")
                q.execute("CREATE INDEX IF NOT EXISTS marketing_event_user ON marketing_events(user_id, kind)")

    def candidate(self, q, user_id: int) -> None:
        q.execute(self.db.ignore_insert + " INTO marketing_registration_candidates(user_id) VALUES (?)", (user_id,))

    def visit(self, payload: dict, *, client_ip: str = "", user_agent: str = "",
              user_id: int | None = None, now: datetime | None = None) -> str:
        if not isinstance(payload, dict):
            raise ValueError("Invalid campaign visit")
        visit_hash = _token_hash(payload.get("token"))
        labels = [_label(payload.get(key, ""), required=key == "source") for key in CAMPAIGN_FIELDS]
        landing_path = payload.get("path", "/")
        landing_path = landing_path if landing_path in {"/", "/chat"} else "/"
        def click(key):
            value = payload.get(key, "")
            return value[:512] if isinstance(value, str) and not re.search(r"[\x00-\x20\x7f]", value) else ""
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + """ INTO marketing_visits
                (visit_hash,user_id,source,medium,campaign,content,landed_at,landing_path,
                 fbclid,ttclid,sccid,client_ip,user_agent) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                      (visit_hash, user_id, *labels, _time(now).isoformat(), landing_path,
                       click("fbclid"), click("ttclid"), click("sccid"), str(client_ip)[:45], str(user_agent)[:512]))
        return visit_hash

    def link(self, user_id: int, token: object, *, now: datetime | None = None) -> bool:
        try:
            key = _token_hash(token)
        except ValueError:
            return False
        moment = _time(now)
        with self.db.transaction(write=True) as q:
            visit = q.execute("SELECT user_id, landed_at FROM marketing_visits WHERE visit_hash=?" + self.db.for_update,
                              (key,)).fetchone()
            if not visit:
                return False
            landed = datetime.fromisoformat(visit["landed_at"])
            if landed > moment or moment - landed > WINDOW:
                return False
            other = linked_counterpart(q, user_id)
            if visit["user_id"] is not None and visit["user_id"] not in {user_id, other}:
                return False
            q.execute("UPDATE marketing_visits SET user_id=? WHERE visit_hash=?", (user_id, key))
            return True

    def _record(self, q, user_id: int, kind: str, reference: str, *, channel: str,
                now: datetime | None = None, currency: str = "", amount: str = "",
                once_per_customer: bool = False) -> bool:
        moment = _time(now)
        other = linked_counterpart(q, user_id)
        other = user_id if other is None else other
        if once_per_customer:
            # Serialize first-event decisions with account linking and other workers.
            q.execute("SELECT user_id FROM customers WHERE user_id IN (?, ?) ORDER BY user_id" + self.db.for_update,
                      (user_id, other)).fetchall()
        if once_per_customer and q.execute(
            "SELECT event_id FROM marketing_events WHERE user_id IN (?, ?) AND kind=? LIMIT 1",
            (user_id, other, kind),
        ).fetchone():
            return False
        visit = q.execute("""SELECT visit_hash,source FROM marketing_visits
            WHERE user_id IN (?, ?) AND landed_at>=? AND landed_at<=?
            ORDER BY landed_at DESC, visit_hash DESC LIMIT 1""",
            (user_id, other, (moment - WINDOW).isoformat(), moment.isoformat())).fetchone()
        event_id = _event_key(kind, reference)
        inserted = q.execute(self.db.ignore_insert + """ INTO marketing_events
            (event_id,user_id,kind,channel,occurred_at,visit_hash,currency,amount,reversed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)""",
            (event_id, user_id, kind, channel, moment.isoformat(),
             visit["visit_hash"] if visit else None, currency, str(amount))).rowcount > 0
        platform = ({"meta":"meta", "facebook":"meta", "instagram":"meta", "fb":"meta", "ig":"meta",
                     "tiktok":"tiktok", "snapchat":"snapchat", "snap":"snapchat"}.get(visit["source"]) if visit else None)
        # Telegram conversions remain first-party only; they are not website events.
        if inserted and platform and channel == "website":
            q.execute(self.db.ignore_insert + """ INTO marketing_exports
                (event_id,platform,status,attempts,next_attempt_at,lease_until,last_error,updated_at)
                VALUES (?, ?, 'pending', 0, ?, NULL, '', ?)""", (event_id, platform, moment.isoformat(), moment.isoformat()))
        return inserted

    def registration(self, user_id: int, channel: str) -> bool:
        with self.db.transaction(write=True) as q:
            if not q.execute("SELECT user_id FROM marketing_registration_candidates WHERE user_id=?", (user_id,)).fetchone():
                return False
            other = linked_counterpart(q, user_id)
            if other is not None and q.execute("SELECT user_id FROM verified_customer_emails WHERE user_id=?", (other,)).fetchone():
                # A second channel for an already verified person is not a new customer.
                return False
            return self._record(q, user_id, "registration", str(user_id), channel=channel, once_per_customer=True)

    def delivered(self, q, user_id: int, request_id: str, channel: str) -> bool:
        return self._record(q, user_id, "first_search", request_id, channel=channel, once_per_customer=True)

    def delivered_now(self, user_id: int, request_id: str, channel: str) -> bool:
        with self.db.transaction(write=True) as q:
            return self.delivered(q, user_id, request_id, channel)

    def purchase(self, q, user_id: int, reference: str, *, channel: str, currency: str, amount: str) -> bool:
        other = linked_counterpart(q, user_id)
        other = user_id if other is None else other
        # The current subscription change has already been recorded in the
        # surrounding payment transaction. Earlier paid changes include ones
        # made before ad tracking was installed.
        changes = q.execute("""SELECT COUNT(*) AS total FROM subscription_changes
            WHERE user_id IN (?, ?) AND (source LIKE ? OR source='telegram_stars')""",
            (user_id, other, "verified %")).fetchone()["total"]
        changes += q.execute("""SELECT COUNT(*) AS total FROM subscription_segments
            WHERE user_id IN (?, ?) AND (source LIKE ? OR source LIKE ?) AND source NOT LIKE ?""",
            (user_id, other, "verified %", "stars:%", "%:future")).fetchone()["total"]
        changes += q.execute("SELECT COUNT(*) AS total FROM vin_credits WHERE user_id IN (?, ?)",
                             (user_id, other)).fetchone()["total"]
        return self._record(q, user_id, "renewal" if changes > 1 else "purchase", reference,
                            channel=channel, currency=currency, amount=amount)

    def reverse_purchase(self, q, reference: str) -> None:
        q.execute("UPDATE marketing_events SET reversed=1 WHERE event_id=?", (_event_key("purchase", reference),))

    def save_spend(self, values: dict) -> None:
        if not isinstance(values, dict):
            raise ValueError("Enter campaign details")
        try:
            day = date.fromisoformat(values.get("date", "")).isoformat()
        except (ValueError, TypeError):
            raise ValueError("Enter a valid spend date") from None
        labels = [_label(values.get(key, ""), required=key == "source") for key in CAMPAIGN_FIELDS]
        currency = values.get("currency", "")
        if currency not in {"NGN", "USD", "GBP", "EUR"}:
            raise ValueError("Choose a supported currency")
        try:
            amount = Decimal(str(values.get("amount", "")))
            if not amount.is_finite() or amount < 0 or amount > Decimal("1000000000000") or amount.as_tuple().exponent < -2:
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError("Enter a valid amount with at most two decimal places") from None
        impressions, clicks = _number(values.get("impressions", 0), "impression count"), _number(values.get("clicks", 0), "click count")
        key = sha256("\0".join([day, *labels, currency]).encode()).hexdigest()
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + """ INTO marketing_spend
                (spend_id,spend_date,source,medium,campaign,content,currency,amount,impressions,clicks,updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (key, day, *labels, currency, str(amount), impressions, clicks, _now().isoformat()))
            q.execute("UPDATE marketing_spend SET amount=?, impressions=?, clicks=?, updated_at=? WHERE spend_id=?",
                      (str(amount), impressions, clicks, _now().isoformat(), key))

    def report(self, start: str = "", end: str = "") -> dict:
        today = _now().astimezone(self.timezone).date()
        try:
            end_date = date.fromisoformat(end) if end else today
            start_date = date.fromisoformat(start) if start else end_date - timedelta(days=29)
        except ValueError:
            raise ValueError("Enter valid report dates") from None
        if start_date > end_date or (end_date - start_date).days > 365:
            raise ValueError("Choose a date range of at most 366 days")
        lower = datetime.combine(start_date, time.min, self.timezone).astimezone(timezone.utc).isoformat()
        upper = datetime.combine(end_date + timedelta(days=1), time.min, self.timezone).astimezone(timezone.utc).isoformat()
        with self.db.transaction() as q:
            visits = q.execute("SELECT * FROM marketing_visits WHERE landed_at>=? AND landed_at<?", (lower, upper)).fetchall()
            events = q.execute("""SELECT e.*,v.source,v.medium,v.campaign,v.content,v.landed_at AS visit_at,
                COALESCE(l.telegram_user_id,e.user_id) AS customer_id FROM marketing_events e
                LEFT JOIN marketing_visits v ON e.visit_hash=v.visit_hash
                LEFT JOIN customer_identity_links l ON e.user_id=l.website_user_id
                WHERE e.reversed=0 ORDER BY e.occurred_at,e.event_id""").fetchall()
            spends = q.execute("SELECT * FROM marketing_spend WHERE spend_date>=? AND spend_date<=?",
                               (start_date.isoformat(), end_date.isoformat())).fetchall()
            exports = q.execute("SELECT platform,status,COUNT(*) AS total FROM marketing_exports GROUP BY platform,status").fetchall()
        groups = {}
        def group(row):
            key = tuple(row[k] or "" for k in CAMPAIGN_FIELDS)
            if not key[0]:
                key = ("unattributed", "", "", "")
            if key not in groups:
                groups[key] = {**dict(zip(CAMPAIGN_FIELDS, key)), "visits": 0,
                    "registrations": 0, "first_searches": 0, "paying_customers": 0,
                    "purchases": 0, "revenue": {}, "spend": {}, "impressions": 0, "clicks": 0}
            return groups[key]
        for row in visits:
            group(row)["visits"] += 1
        seen = {"registration": set(), "first_search": set(), "purchase": set()}
        for row in events:
            kind, customer = row["kind"], row["customer_id"]
            first = kind in seen and customer not in seen[kind]
            if kind in seen:
                seen[kind].add(customer)
            # Tagged outcomes belong to the click date, even if they happened
            # after the selected dates. Untagged outcomes use the event date.
            counted_at = row["visit_at"] if row["visit_at"] else row["occurred_at"]
            if not lower <= counted_at < upper:
                continue
            result = group(row)
            if kind in {"registration", "first_search"} and first:
                result["registrations" if kind == "registration" else "first_searches"] += 1
            elif kind in {"purchase", "renewal"}:
                result["purchases"] += 1
                if kind == "purchase" and first:
                    result["paying_customers"] += 1
                currency = row["currency"]
                result["revenue"][currency] = str(Decimal(result["revenue"].get(currency, "0")) + Decimal(row["amount"]))
        for row in spends:
            result = group(row)
            currency = row["currency"]
            result["spend"][currency] = str(Decimal(result["spend"].get(currency, "0")) + Decimal(row["amount"]))
            result["impressions"] += row["impressions"]
            result["clicks"] += row["clicks"]
        return {"start": start_date.isoformat(), "end": end_date.isoformat(), "timezone": str(self.timezone),
                "attribution_window_days": 7, "exports": [dict(row) for row in exports],
                "rows": sorted(groups.values(), key=lambda item: (-item["visits"], item["source"]))}

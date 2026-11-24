"""Registration, entitlements and atomic search and VIN reservations."""

from __future__ import annotations

from dataclasses import dataclass
import calendar
from datetime import datetime, timedelta, timezone
import re
from zoneinfo import ZoneInfo

from car_finder.database import Database
from car_finder.marketing import Marketing
from car_finder.plans import PLANS, Plan, active_plan, plan_expiry
from car_finder.account_links import initialize_links, linked_counterpart, subscription_owner


@dataclass(frozen=True)
class Account:
    user_id: int
    chat_id: int
    full_name: str | None
    email: str | None
    registration_state: str
    plan: Plan
    plan_expires_at: datetime | None
    has_car_context: bool
    awaiting_clarification: bool


def _dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _utc(value: str | None) -> datetime | None:
    result = _dt(value)
    if result and result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc) if result else None


def valid_email(value: str) -> bool:
    return len(value) <= 254 and bool(re.fullmatch(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+", value))


def is_greeting(value: str) -> bool:
    words = " ".join(re.findall(r"[^\W\d_]+", value.casefold()))
    return words in {"hi", "hii", "hello", "hey", "hey there", "hi there", "hello there",
                     "good morning", "good afternoon", "good evening"}


class Accounts:
    def __init__(self, database: Database, timezone_name: str = "Africa/Lagos"):
        self.db = database
        self.timezone = ZoneInfo(timezone_name)
        initialize_links(database)
        self.marketing = Marketing(database, timezone_name)
        with self.db.transaction(write=True) as q:
            q.execute("""
                CREATE TABLE IF NOT EXISTS customers (
                    user_id BIGINT PRIMARY KEY,
                    chat_id BIGINT NOT NULL,
                    full_name VARCHAR(200), email VARCHAR(254),
                    registration_state VARCHAR(20) NOT NULL,
                    plan_code VARCHAR(32) NOT NULL DEFAULT 'free', plan_expires_at VARCHAR(40),
                    has_car_context INTEGER NOT NULL DEFAULT 0,
                    awaiting_clarification INTEGER NOT NULL DEFAULT 0,
                    created_at VARCHAR(40) NOT NULL
                )
            """)
            reservation_index = ", INDEX result_user_day (user_id, local_day, status)" if self.db.mysql else ""
            q.execute(f"""
                CREATE TABLE IF NOT EXISTS result_reservations (
                    request_id VARCHAR(100) PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    local_day VARCHAR(10) NOT NULL,
                    status VARCHAR(12) NOT NULL,
                    created_at VARCHAR(40) NOT NULL{reservation_index}
                )
            """)
            if not self.db.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS result_user_day ON result_reservations(user_id, local_day, status)")
            vin_index = ", INDEX vin_user_day (user_id, local_day, status)" if self.db.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS vin_reservations (
                request_id VARCHAR(100) PRIMARY KEY, user_id BIGINT NOT NULL,
                local_day VARCHAR(10) NOT NULL, status VARCHAR(12) NOT NULL,
                created_at VARCHAR(40) NOT NULL{vin_index}
            )""")
            if not self.db.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS vin_user_day ON vin_reservations(user_id, local_day, status)")
            q.execute("""
                CREATE TABLE IF NOT EXISTS subscription_changes (
                    change_id VARCHAR(40) PRIMARY KEY, user_id BIGINT NOT NULL,
                    plan_code VARCHAR(32) NOT NULL, expires_at VARCHAR(40),
                    recorded_at VARCHAR(40) NOT NULL, source VARCHAR(80) NOT NULL
                )
            """)
            q.execute("""CREATE TABLE IF NOT EXISTS subscription_period_starts (
                change_id VARCHAR(40) PRIMARY KEY, starts_at VARCHAR(40) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_blocks (
                user_id BIGINT PRIMARY KEY, blocked_at VARCHAR(40) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_registration_origins (
                user_id BIGINT PRIMARY KEY, first_update_id BIGINT NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_channels (
                user_id BIGINT PRIMARY KEY, channel VARCHAR(20) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS website_accounts (
                email_key VARCHAR(254) PRIMARY KEY, user_id BIGINT NOT NULL UNIQUE,
                password_hash VARCHAR(255) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS admin_actions (
                action_id VARCHAR(36) PRIMARY KEY, user_id BIGINT NOT NULL,
                action VARCHAR(40) NOT NULL, actor VARCHAR(100) NOT NULL,
                details TEXT NOT NULL, created_at VARCHAR(40) NOT NULL
            )""")

    def _account(self, row, now: datetime | None = None, *, plan_row=None) -> Account:
        plan_row = plan_row or row
        expires = _dt(plan_row["plan_expires_at"])
        return Account(
            user_id=row["user_id"], chat_id=row["chat_id"], full_name=row["full_name"], email=row["email"],
            registration_state=row["registration_state"], plan=active_plan(plan_row["plan_code"], expires, now),
            plan_expires_at=expires, has_car_context=bool(row["has_car_context"]),
            awaiting_clarification=bool(row["awaiting_clarification"]),
        )

    def get_or_create(self, user_id: int, chat_id: int) -> Account:
        return self.get_or_create_with_status(user_id, chat_id)[0]

    def get_or_create_with_status(self, user_id: int, chat_id: int,
                                  *, update_id: int | None = None) -> tuple[Account, bool]:
        now = datetime.now(timezone.utc).isoformat()
        with self.db.transaction(write=True) as q:
            created = q.execute(
                self.db.ignore_insert + " INTO customers(user_id, chat_id, registration_state, created_at) VALUES (?, ?, 'name', ?)",
                (user_id, chat_id, now),
            ).rowcount > 0
            if created and update_id is not None:
                q.execute("INSERT INTO customer_registration_origins(user_id, first_update_id) VALUES (?, ?)",
                          (user_id, update_id))
            if created:
                self.marketing.candidate(q, user_id)
            q.execute("UPDATE customers SET chat_id=? WHERE user_id=?", (chat_id, user_id))
            row = q.execute("SELECT * FROM customers WHERE user_id=?", (user_id,)).fetchone()
            owner = subscription_owner(q, user_id)
            plan_row = q.execute("SELECT plan_code, plan_expires_at FROM customers WHERE user_id=?", (owner,)).fetchone() if owner != user_id else None
            initial_update = bool(update_id is not None and q.execute(
                "SELECT user_id FROM customer_registration_origins WHERE user_id=? AND first_update_id=?",
                (user_id, update_id),
            ).fetchone())
        return self._account(row, plan_row=plan_row), created or initial_update

    def get(self, user_id: int) -> Account | None:
        with self.db.transaction() as q:
            row = q.execute("SELECT * FROM customers WHERE user_id=?", (user_id,)).fetchone()
            owner = subscription_owner(q, user_id) if row else user_id
            plan_row = q.execute("SELECT plan_code, plan_expires_at FROM customers WHERE user_id=?", (owner,)).fetchone() if owner != user_id else None
        return self._account(row, plan_row=plan_row) if row else None

    def is_blocked(self, user_id: int) -> bool:
        with self.db.transaction() as q:
            other = linked_counterpart(q, user_id)
            return bool(q.execute("SELECT user_id FROM customer_blocks WHERE user_id IN (?, ?)",
                                  (user_id, other if other is not None else user_id)).fetchone())

    def channel(self, user_id: int) -> str:
        with self.db.transaction() as q:
            row = q.execute("SELECT channel FROM customer_channels WHERE user_id=?", (user_id,)).fetchone()
        return row["channel"] if row else "telegram"

    def linked_account(self, user_id: int) -> int | None:
        with self.db.transaction() as q:
            return linked_counterpart(q, user_id)

    def email_verified(self, user_id: int, email: str | None) -> bool:
        if not valid_email(email or ""):
            return False
        with self.db.transaction() as q:
            row = q.execute("SELECT email_key FROM verified_customer_emails WHERE user_id=?", (user_id,)).fetchone()
        return bool(row and row["email_key"] == email.strip().casefold())

    def begin_email_verification(self, user_id: int) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE customers SET registration_state='email_code' WHERE user_id=?", (user_id,))

    def request_email(self, user_id: int) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE customers SET registration_state='email' WHERE user_id=?", (user_id,))

    def mark_verified_email(self, user_id: int, email: str, *, channel: str,
                            expected_telegram_user_id: int | None = None) -> str | None:
        """Record a proved email and link only identities proved on both channels."""
        email = email.strip()
        if not valid_email(email) or channel not in {"telegram", "website"}:
            raise ValueError("A valid email is required.")
        key, now = email.casefold(), datetime.now(timezone.utc).isoformat()
        counterpart = None
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            if not row:
                raise ValueError("Account not found.")
            actual = q.execute("SELECT channel FROM customer_channels WHERE user_id=?", (user_id,)).fetchone()
            if (actual["channel"] if actual else "telegram") != channel:
                raise ValueError("Invalid account channel.")
            other = linked_counterpart(q, user_id)
            if expected_telegram_user_id is not None:
                if channel != "website":
                    raise ValueError("Invalid account channel.")
                telegram = q.execute("""SELECT c.email,c.registration_state,v.email_key,
                        COALESCE(ch.channel, 'telegram') AS channel
                    FROM customers c JOIN verified_customer_emails v ON v.user_id=c.user_id
                    JOIN verified_telegram_emails t ON t.user_id=c.user_id AND t.email_key=v.email_key
                    LEFT JOIN customer_channels ch ON ch.user_id=c.user_id
                    WHERE c.user_id=?""" + self.db.for_update, (expected_telegram_user_id,)).fetchone()
                if (not telegram or telegram["channel"] != "telegram" or
                        telegram["registration_state"] != "complete" or telegram["email_key"] != key or
                        (telegram["email"] or "").strip().casefold() != key or
                        (other is not None and other != expected_telegram_user_id)):
                    raise ValueError("Your Telegram account changed. Send /pay for a new link.")
            if channel == "telegram":
                existing = q.execute("SELECT user_id FROM verified_telegram_emails WHERE email_key=?", (key,)).fetchone()
                if existing and existing["user_id"] != user_id:
                    raise ValueError("This email is already verified on another Telegram account. Contact the administrator.")
                if other is not None:
                    website_account = q.execute("SELECT user_id FROM website_accounts WHERE email_key=?", (key,)).fetchone()
                    if website_account and website_account["user_id"] != other:
                        raise ValueError("That email is already used by another website account.")
                    q.execute("UPDATE website_accounts SET email_key=? WHERE user_id=?", (key, other))
                    q.execute("UPDATE customers SET email=? WHERE user_id=?", (email, other))
                    q.execute("UPDATE verified_customer_emails SET email_key=?, verified_at=? WHERE user_id=?", (key, now, other))
                q.execute("DELETE FROM verified_telegram_emails WHERE user_id=?", (user_id,))
                q.execute("INSERT INTO verified_telegram_emails(email_key,user_id) VALUES (?, ?)", (key, user_id))
            else:
                website = q.execute("SELECT email_key FROM website_accounts WHERE user_id=?", (user_id,)).fetchone()
                if not website:
                    raise ValueError("Website account not found.")
                existing = q.execute("SELECT user_id FROM website_accounts WHERE email_key=?", (key,)).fetchone()
                if existing and existing["user_id"] != user_id:
                    raise ValueError("That email is already used by another website account.")
                if other is not None:
                    existing_tg = q.execute("SELECT user_id FROM verified_telegram_emails WHERE email_key=?", (key,)).fetchone()
                    if existing_tg and existing_tg["user_id"] != other:
                        raise ValueError("This email is already verified on another Telegram account.")
                    q.execute("DELETE FROM verified_telegram_emails WHERE user_id=?", (other,))
                    q.execute("INSERT INTO verified_telegram_emails(email_key,user_id) VALUES (?, ?)", (key, other))
                    q.execute("UPDATE customers SET email=? WHERE user_id=?", (email, other))
                    q.execute("UPDATE verified_customer_emails SET email_key=?, verified_at=? WHERE user_id=?", (key, now, other))
                q.execute("UPDATE website_accounts SET email_key=? WHERE user_id=?", (key, user_id))
            q.execute("UPDATE customers SET email=?, registration_state='complete' WHERE user_id=?", (email, user_id))
            q.execute(self.db.ignore_insert + " INTO verified_customer_emails(user_id,email_key,verified_at) VALUES (?, ?, ?)",
                      (user_id, key, now))
            q.execute("UPDATE verified_customer_emails SET email_key=?, verified_at=? WHERE user_id=?", (key, now, user_id))
        if other is None:
            with self.db.transaction() as q:
                if channel == "telegram":
                    candidate = q.execute("""SELECT w.user_id FROM website_accounts w JOIN verified_customer_emails v
                        ON v.user_id=w.user_id AND v.email_key=w.email_key WHERE w.email_key=?""", (key,)).fetchone()
                else:
                    candidate = q.execute("SELECT user_id FROM verified_telegram_emails WHERE email_key=?", (key,)).fetchone()
                counterpart = candidate["user_id"] if candidate else None
        note = None
        if counterpart is not None:
            try:
                website_id, telegram_id = (user_id, counterpart) if channel == "website" else (counterpart, user_id)
                self._link_verified_accounts(website_id, telegram_id)
            except ValueError as exc:
                note = str(exc)
        self.marketing.registration(user_id, channel)
        return note

    def _link_verified_accounts(self, website_id: int, telegram_id: int) -> None:
        import uuid
        from car_finder.search_preferences import SearchPreferences

        preferences = SearchPreferences(self.db)
        now = datetime.now(timezone.utc)
        with self.db.transaction(write=True) as q:
            rows = q.execute("SELECT * FROM customers WHERE user_id IN (?, ?) ORDER BY user_id" + self.db.for_update,
                             (website_id, telegram_id)).fetchall()
            users = {row["user_id"]: row for row in rows}
            web, telegram = users.get(website_id), users.get(telegram_id)
            if not web or not telegram:
                raise ValueError("Both accounts must be registered before linking.")
            web_proof = q.execute("SELECT email_key FROM verified_customer_emails WHERE user_id=?", (website_id,)).fetchone()
            telegram_proof = q.execute("SELECT email_key FROM verified_customer_emails WHERE user_id=?", (telegram_id,)).fetchone()
            if (not web_proof or not telegram_proof or web_proof["email_key"] != telegram_proof["email_key"] or
                (web["email"] or "").strip().casefold() != web_proof["email_key"] or
                (telegram["email"] or "").strip().casefold() != telegram_proof["email_key"]):
                raise ValueError("The email must be verified on both accounts before linking.")
            web_link, telegram_link = linked_counterpart(q, website_id), linked_counterpart(q, telegram_id)
            if web_link == telegram_id and telegram_link == website_id:
                return
            if web_link is not None or telegram_link is not None:
                raise ValueError("One account is already linked. Please contact the administrator.")
            # A concurrent preference update must either finish before the link
            # or observe the new shared owner after it commits.
            for linked_id in sorted((website_id, telegram_id)):
                preferences.lock_user(q, linked_id)
            blocked = q.execute("SELECT user_id FROM customer_blocks WHERE user_id IN (?, ?)",
                                (website_id, telegram_id)).fetchone()
            web_plan = active_plan(web["plan_code"], _dt(web["plan_expires_at"]), now)
            telegram_plan = active_plan(telegram["plan_code"], _dt(telegram["plan_expires_at"]), now)
            if web_plan.code != "free" and telegram_plan.code != "free":
                raise ValueError("Both accounts have active paid plans. Please contact the administrator so neither subscription is lost.")
            if web_plan.code != "free":
                q.execute("UPDATE customers SET plan_code=?, plan_expires_at=? WHERE user_id=?",
                          (web["plan_code"], web["plan_expires_at"], telegram_id))
                q.execute("INSERT INTO subscription_changes(change_id,user_id,plan_code,expires_at,recorded_at,source) "
                          "VALUES (?, ?, ?, ?, ?, ?)", (str(uuid.uuid4()), telegram_id, web["plan_code"],
                                                        web["plan_expires_at"], now.isoformat(), "linked website account"))
            if not web["full_name"] and telegram["full_name"]:
                q.execute("UPDATE customers SET full_name=? WHERE user_id=?", (telegram["full_name"], website_id))
            elif not telegram["full_name"] and web["full_name"]:
                q.execute("UPDATE customers SET full_name=? WHERE user_id=?", (web["full_name"], telegram_id))
            q.execute("UPDATE customers SET plan_code='free', plan_expires_at=NULL WHERE user_id=?", (website_id,))
            for table in ("result_reservations", "vin_reservations"):
                q.execute(f"UPDATE {table} SET user_id=? WHERE user_id=?", (telegram_id, website_id))
            q.execute("INSERT INTO customer_identity_links(website_user_id,telegram_user_id,linked_at) VALUES (?, ?, ?)",
                      (website_id, telegram_id, now.isoformat()))
            if blocked:
                for linked_id in (website_id, telegram_id):
                    q.execute(self.db.ignore_insert + " INTO customer_blocks(user_id,blocked_at) VALUES (?, ?)",
                              (linked_id, now.isoformat()))
            q.execute("INSERT INTO admin_actions(action_id,user_id,action,actor,details,created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (str(uuid.uuid4()), telegram_id, "link_accounts", "email verification", str(website_id), now.isoformat()))

    def set_blocked(self, user_id: int, blocked: bool, *, actor: str = "admin") -> None:
        import uuid
        with self.db.transaction(write=True) as q:
            user = q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            if not user:
                raise ValueError("Account not found")
            now = datetime.now(timezone.utc).isoformat()
            other = linked_counterpart(q, user_id)
            if blocked:
                q.execute(self.db.ignore_insert + " INTO customer_blocks(user_id, blocked_at) VALUES (?, ?)", (user_id, now))
                if other is not None:
                    q.execute(self.db.ignore_insert + " INTO customer_blocks(user_id, blocked_at) VALUES (?, ?)", (other, now))
            else:
                q.execute("DELETE FROM customer_blocks WHERE user_id=?", (user_id,))
                if other is not None:
                    q.execute("DELETE FROM customer_blocks WHERE user_id=?", (other,))
            q.execute("INSERT INTO admin_actions(action_id, user_id, action, actor, details, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (str(uuid.uuid4()), user_id, "block" if blocked else "unblock", actor, "", now))

    def save_name(self, user_id: int, name: str | None) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE customers SET full_name=?, registration_state='email' WHERE user_id=?", (name, user_id))

    def update_name(self, user_id: int, name: str, *, actor: str = "admin") -> None:
        import uuid
        name = name.strip()
        if not 2 <= len(name) <= 200:
            raise ValueError("Enter a name between 2 and 200 characters")
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            if not row:
                raise ValueError("Account not found")
            q.execute("UPDATE customers SET full_name=? WHERE user_id=?", (name, user_id))
            q.execute("INSERT INTO admin_actions(action_id, user_id, action, actor, details, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (str(uuid.uuid4()), user_id, "update_name", actor, "", datetime.now(timezone.utc).isoformat()))

    def save_email(self, user_id: int, email: str | None) -> None:
        with self.db.transaction(write=True) as q:
            channel = q.execute("SELECT channel FROM customer_channels WHERE user_id=?", (user_id,)).fetchone()
            other = linked_counterpart(q, user_id)
            if (channel and channel["channel"] == "website") or other is not None:
                if not valid_email(email or ""):
                    raise ValueError("A valid email address is required.")
                website_id = user_id if channel and channel["channel"] == "website" else other
                email_key = email.strip().casefold()
                existing = q.execute("SELECT user_id FROM website_accounts WHERE email_key=?", (email_key,)).fetchone()
                if existing and existing["user_id"] != website_id:
                    raise ValueError("That email is already used by another website account.")
                q.execute("UPDATE website_accounts SET email_key=? WHERE user_id=?", (email_key, website_id))
                if other is not None:
                    q.execute("UPDATE customers SET email=? WHERE user_id=?", (email, other))
            q.execute("UPDATE customers SET email=?, registration_state='complete' WHERE user_id=?", (email, user_id))

    def edit_profile(self, user_id: int) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE customers SET registration_state='name' WHERE user_id=?", (user_id,))

    def set_context(self, user_id: int, *, has_car_context: bool, awaiting_clarification: bool) -> None:
        with self.db.transaction(write=True) as q:
            q.execute(
                "UPDATE customers SET has_car_context=?, awaiting_clarification=? WHERE user_id=?",
                (int(has_car_context), int(awaiting_clarification), user_id),
            )

    def set_plan(self, user_id: int, code: str, expires_at: datetime | None,
                 *, source: str = "admin", extend_by_plan: bool = False) -> None:
        import uuid
        if code not in PLANS or (code != "free" and expires_at is None and not extend_by_plan):
            raise ValueError("A valid plan and expiry are required")
        if expires_at is not None:
            if expires_at.tzinfo is None:
                raise ValueError("Expiry must include a timezone")
            expires_at = expires_at.astimezone(timezone.utc)
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            if not row:
                raise ValueError("Account not found; the user must register first")
            owner = subscription_owner(q, user_id)
            if owner != user_id:
                row = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update, (owner,)).fetchone()
            now = datetime.now(timezone.utc)
            old_expiry = _dt(row["plan_expires_at"])
            if old_expiry and old_expiry.tzinfo is None:
                old_expiry = old_expiry.replace(tzinfo=timezone.utc)
            if extend_by_plan:
                start = old_expiry if code == row["plan_code"] and old_expiry and old_expiry > now else now
                expires_at = plan_expiry(PLANS[code], start)
            else:
                start = (old_expiry if code == row["plan_code"] and old_expiry and old_expiry > now
                         and expires_at and expires_at > old_expiry else now)
            expiry = expires_at.isoformat() if expires_at else None
            q.execute("UPDATE customers SET plan_code=?, plan_expires_at=? WHERE user_id=?", (code, expiry, owner))
            change_id = str(uuid.uuid4())
            q.execute("""INSERT INTO subscription_changes(change_id, user_id, plan_code, expires_at, recorded_at, source)
                         VALUES (?, ?, ?, ?, ?, ?)""", (change_id, owner, code, expiry, now.isoformat(), source))
            if code != "free" and expires_at and expires_at > start:
                q.execute("INSERT INTO subscription_period_starts(change_id, starts_at) VALUES (?, ?)",
                          (change_id, start.isoformat()))

    def reserve_result(self, user_id: int, request_id: str, now: datetime | None = None) -> bool:
        return self._reserve_quota(user_id, request_id, "result_reservations", "daily_results", now)

    def reserve_vin(self, user_id: int, request_id: str, now: datetime | None = None) -> bool:
        return self._reserve_quota(user_id, request_id, "vin_reservations", "vin_checks_per_payment", now)

    @staticmethod
    def _previous_period_start(code: str, end: datetime) -> datetime:
        if code.endswith("_monthly"):
            month = 12 if end.month == 1 else end.month - 1
            year = end.year - (end.month == 1)
            return end.replace(year=year, month=month, day=min(end.day, calendar.monthrange(year, month)[1]))
        return end - timedelta(days=PLANS[code].duration_days or 0)

    def _inferred_start(self, code: str, end: datetime, now: datetime, created: datetime | None) -> datetime:
        start = self._previous_period_start(code, end)
        if start > now:
            start = created if created and created <= now else datetime.min.replace(tzinfo=timezone.utc)
        return max(start, created) if created and created <= now else start

    def _subscription_periods(self, q, user_id: int, now: datetime, *, linked_website_id: int | None = None):
        """Reconstruct paid periods, preserving the original website history after linking."""
        customer = q.execute("SELECT created_at FROM customers WHERE user_id=?", (user_id,)).fetchone()
        created = _utc(customer["created_at"]) if customer else None
        next_second = (now.replace(microsecond=0) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
        changes = q.execute("""SELECT c.change_id, c.plan_code, c.expires_at, c.recorded_at, c.source, p.starts_at
            FROM subscription_changes c LEFT JOIN subscription_period_starts p ON p.change_id=c.change_id
            WHERE c.user_id=? AND c.recorded_at<?""", (user_id, next_second)).fetchall()
        # ISO strings with zero and nonzero fractions do not sort correctly
        # against each other, so order and compare their parsed timestamps.
        changes = sorted(changes, key=lambda change: (_utc(change["recorded_at"]), change["change_id"]))
        periods = []
        for change in changes:
            code, recorded, end = change["plan_code"], _utc(change["recorded_at"]), _utc(change["expires_at"])
            if recorded > now:
                continue
            if code not in PLANS or code == "free" or end is None or end <= recorded:
                periods = []
                continue
            if change["source"] == "linked website account" and linked_website_id is not None:
                web_periods = self._subscription_periods(q, linked_website_id, recorded)
                if web_periods and web_periods[-1][0] == code and web_periods[-1][2] == end:
                    periods = web_periods
                else:
                    web = q.execute("SELECT created_at FROM customers WHERE user_id=?", (linked_website_id,)).fetchone()
                    web_created = _utc(web["created_at"]) if web else created
                    periods = [(code, self._inferred_start(code, end, recorded, web_created), end)]
                continue
            start = _utc(change["starts_at"])
            if start is not None and start > recorded:
                if not periods or periods[-1][0] != code or periods[-1][2] != start:
                    periods = [(code, self._inferred_start(code, start, recorded, created), start)]
                periods.append((code, start, end))
            elif start is not None:
                periods = [(code, start, end)]
            elif periods and periods[-1][0] == code and periods[-1][2] > recorded and end > periods[-1][2]:
                # Legacy changes did not store a period start. Their preceding
                # expiry supplies the boundary for same-plan renewals.
                periods.append((code, periods[-1][2], end))
            else:
                periods = [(code, recorded, end)]
        return periods

    def _vin_allowance_period(self, q, owner: int, row, now: datetime) -> tuple[datetime, datetime]:
        expiry = _utc(row["plan_expires_at"])
        other = linked_counterpart(q, owner)
        periods = self._subscription_periods(q, owner, now, linked_website_id=other)
        if periods and periods[-1][0] == row["plan_code"] and periods[-1][2] == expiry:
            for _, start, end in periods:
                if start <= now < end:
                    return start, end

        # Imported accounts may have no matching purchase history. Infer a
        # period from the subscription expiry while preserving recorded usage.
        end = expiry
        created = _utc(row["created_at"])
        if other is not None:
            linked = q.execute("SELECT created_at FROM customers WHERE user_id=?", (other,)).fetchone()
            linked_created = _utc(linked["created_at"]) if linked else None
            if linked_created and (created is None or linked_created < created):
                created = linked_created
        while end > now:
            start = self._previous_period_start(row["plan_code"], end)
            if start <= now:
                return (max(start, created) if created and created <= now else start), end
            end = start
        return self._inferred_start(row["plan_code"], expiry, now, created), expiry

    @staticmethod
    def _vin_usage_between(q, owner: int, start: datetime, now: datetime) -> int:
        first_second = start.strftime("%Y-%m-%dT%H:%M:%S")
        next_second = (now.replace(microsecond=0) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
        rows = q.execute("""SELECT created_at FROM vin_reservations
            WHERE user_id=? AND created_at>=? AND created_at<? AND status IN ('reserved', 'completed')""",
            (owner, first_second, next_second)).fetchall()
        return sum(1 for reservation in rows if start <= _utc(reservation["created_at"]) <= now)

    def _vin_used_in_allowance(self, q, owner: int, row, now: datetime) -> int:
        start, _ = self._vin_allowance_period(q, owner, row, now)
        return self._vin_usage_between(q, owner, start, now)

    def _reserve_quota(self, user_id: int, request_id: str, table: str, limit_name: str,
                       now: datetime | None = None) -> bool:
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            if row is None:
                raise ValueError("Account is not registered")
            owner = subscription_owner(q, user_id)
            if owner != user_id:
                row = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update, (owner,)).fetchone()
            # A payment may have completed while this request waited for the
            # owner lock; timestamp the reservation only after acquiring it.
            now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            day = now.astimezone(self.timezone).date().isoformat()
            existing = q.execute(f"SELECT user_id, status FROM {table} WHERE request_id=?", (request_id,)).fetchone()
            if existing:
                if existing["user_id"] != owner:
                    raise ValueError("Reservation belongs to another account")
                return existing["status"] in {"reserved", "completed"}
            limit = getattr(self._account(row, now).plan, limit_name)
            if limit is not None:
                if table == "vin_reservations":
                    count = self._vin_used_in_allowance(q, owner, row, now) if limit else 0
                else:
                    count = q.execute(
                        f"SELECT COUNT(*) AS total FROM {table} WHERE user_id=? AND local_day=? "
                        "AND status IN ('reserved', 'completed')", (owner, day),
                    ).fetchone()["total"]
                if count >= limit:
                    return False
            q.execute(
                f"INSERT INTO {table}(request_id, user_id, local_day, status, created_at) "
                "VALUES (?, ?, ?, 'reserved', ?)", (request_id, owner, day, now.isoformat()),
            )
        return True

    def finish_result(self, request_id: str, *, delivered: bool) -> None:
        self._finish_quota(request_id, "result_reservations", delivered=delivered)

    def finish_vin(self, request_id: str, *, delivered: bool) -> None:
        self._finish_quota(request_id, "vin_reservations", delivered=delivered)

    def _finish_quota(self, request_id: str, table: str, *, delivered: bool) -> None:
        with self.db.transaction(write=True) as q:
            if delivered:
                if table == "result_reservations":
                    reservation = q.execute("SELECT user_id,status FROM result_reservations WHERE request_id=?" + self.db.for_update,
                                            (request_id,)).fetchone()
                    if reservation and reservation["status"] == "reserved":
                        self.marketing.delivered(q, reservation["user_id"], request_id, "telegram")
                q.execute(f"UPDATE {table} SET status='completed' WHERE request_id=?", (request_id,))
            else:
                q.execute(f"DELETE FROM {table} WHERE request_id=? AND status='reserved'", (request_id,))

    def used_today(self, user_id: int, now: datetime | None = None) -> int:
        return self._used_today(user_id, "result_reservations", now)

    def vin_used_today(self, user_id: int, now: datetime | None = None) -> int:
        return self._used_today(user_id, "vin_reservations", now)

    def vin_used_in_allowance(self, user_id: int, now: datetime | None = None) -> int:
        return self.vin_allowance_status(user_id, now)[0]

    def vin_allowance_status(self, user_id: int, now: datetime | None = None) -> tuple[int, datetime | None]:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self.db.transaction() as q:
            owner = subscription_owner(q, user_id)
            row = q.execute("SELECT * FROM customers WHERE user_id=?", (owner,)).fetchone()
            if not row or self._account(row, now).plan.code == "free":
                return 0, None
            start, end = self._vin_allowance_period(q, owner, row, now)
            used = self._vin_usage_between(q, owner, start, now)
            return used, end

    def _used_today(self, user_id: int, table: str, now: datetime | None = None) -> int:
        day = (now or datetime.now(timezone.utc)).astimezone(self.timezone).date().isoformat()
        with self.db.transaction() as q:
            owner = subscription_owner(q, user_id)
            row = q.execute(
                f"SELECT COUNT(*) AS total FROM {table} WHERE user_id=? AND local_day=? AND status='completed'",
                (owner, day),
            ).fetchone()
        return row["total"]

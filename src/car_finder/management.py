"""Manual payments, support messages and data for the operator dashboard."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import secrets
import uuid

from car_finder.database import Database
from car_finder.marketing import Marketing
from car_finder.account_links import initialize_links, linked_counterpart, subscription_owner
from car_finder.payment_options import DEFAULT_PAYMENT_METHOD, PAYMENT_METHODS, selected_payment_method
from car_finder.plans import NGN_PER_USD, PLANS, PRICE_SCHEDULE_REVISION, active_plan, plan_expiry
from car_finder.stars import StarsPayments


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def amount(value: object) -> Decimal:
    try:
        text = str(value).strip().replace(",", "")
        result = Decimal(text)
        if not result.is_finite() or result <= 0 or result > Decimal("1000000000") or result.as_tuple().exponent < -2:
            raise ValueError
        return result.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Enter a positive amount with at most two decimal places") from exc


class Management:
    def __init__(self, database: Database):
        self.db = database
        initialize_links(database)
        self.marketing = Marketing(database)
        self.stars = StarsPayments(database)
        with database.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS payment_settings (
                setting_key VARCHAR(80) PRIMARY KEY, setting_value TEXT NOT NULL
            )""")
            payment_indexes = ", INDEX payment_status (status, reported_at)" if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS payment_requests (
                reference VARCHAR(32) PRIMARY KEY, user_id BIGINT NOT NULL,
                request_id VARCHAR(100) NOT NULL UNIQUE, plan_code VARCHAR(32) NOT NULL,
                currency VARCHAR(3) NOT NULL, expected_amount VARCHAR(32) NOT NULL,
                bank_details TEXT NOT NULL, claimed_amount VARCHAR(32), status VARCHAR(20) NOT NULL,
                created_at VARCHAR(40) NOT NULL, reported_at VARCHAR(40), reviewed_at VARCHAR(40),
                reviewed_by VARCHAR(100){payment_indexes}
            )""")
            support_indexes = (", INDEX support_user_time (user_id, created_at), "
                               "INDEX support_unread (direction, read_at)") if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS support_messages (
                message_id VARCHAR(36) PRIMARY KEY, user_id BIGINT NOT NULL,
                request_id VARCHAR(100) UNIQUE, direction VARCHAR(10) NOT NULL,
                body TEXT NOT NULL, status VARCHAR(20) NOT NULL,
                created_at VARCHAR(40) NOT NULL, read_at VARCHAR(40), error_code VARCHAR(40){support_indexes}
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS payment_status ON payment_requests(status, reported_at)")
                q.execute("CREATE INDEX IF NOT EXISTS support_user_time ON support_messages(user_id, created_at)")
                q.execute("CREATE INDEX IF NOT EXISTS support_unread ON support_messages(direction, read_at)")

    def payment_configuration(self) -> dict[str, str]:
        with self.db.transaction() as q:
            rows = q.execute("SELECT setting_key, setting_value FROM payment_settings").fetchall()
        values = {row["setting_key"]: row["setting_value"] for row in rows}
        config = {key: values.get(key, "") for key in (
            "ngn_bank", "usd_bank", "usd_tier1_weekly", "usd_tier1_monthly", "usd_tier2_monthly", "usd_tier3_monthly",
        )}
        config["payment_method"] = values.get("payment_method", DEFAULT_PAYMENT_METHOD)
        return config

    def seed_bank_details(self, ngn: str = "", usd: str = "") -> None:
        """Set initial bank accounts once, without replacing admin edits."""
        defaults = {"ngn_bank": ngn.strip(), "usd_bank": usd.strip()}
        if any(len(value) > 1500 for value in defaults.values()):
            raise ValueError("Bank details must be at most 1,500 characters per currency")
        with self.db.transaction(write=True) as q:
            for key, value in defaults.items():
                if value:
                    q.execute(self.db.ignore_insert + " INTO payment_settings(setting_key, setting_value) VALUES (?, ?)",
                              (key, value))

    def seed_usd_prices(self, ngn_per_usd: str = "") -> None:
        """Apply the current price schedule once, then preserve subsequent admin edits."""
        rate = amount(ngn_per_usd.strip() or str(NGN_PER_USD))
        marker = str(rate) + ":" + ",".join(str(plan.price_ngn) for plan in PLANS.values())
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + " INTO payment_settings(setting_key, setting_value) VALUES (?, ?)",
                      ("usd_price_schedule_revision", ""))
            revision = q.execute("SELECT setting_value FROM payment_settings WHERE setting_key=?" + self.db.for_update,
                                 ("usd_price_schedule_revision",)).fetchone()["setting_value"]
            apply_schedule = revision != PRICE_SCHEDULE_REVISION
            q.execute(self.db.ignore_insert + " INTO payment_settings(setting_key, setting_value) VALUES (?, ?)",
                      ("usd_ngn_rate_applied", ""))
            previous = q.execute("SELECT setting_value FROM payment_settings WHERE setting_key=?" + self.db.for_update,
                                 ("usd_ngn_rate_applied",)).fetchone()["setting_value"]
            if previous == marker and not apply_schedule:
                return
            old_rate, separator, old_price_list = previous.partition(":")
            old_prices = old_price_list.split(",")
            comparable = (separator and old_rate == str(rate) and len(old_prices) == len(PLANS)
                          and all(value.isdigit() for value in old_prices))
            for index, (code, plan) in enumerate(PLANS.items()):
                if code == "free":
                    continue
                if not apply_schedule and comparable and old_prices[index] == str(plan.price_ngn):
                    continue
                value = str((Decimal(plan.price_ngn) / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                key = f"usd_{code}"
                q.execute(self.db.ignore_insert + " INTO payment_settings(setting_key, setting_value) VALUES (?, ?)", (key, value))
                q.execute("UPDATE payment_settings SET setting_value=? WHERE setting_key=?", (value, key))
            q.execute("UPDATE payment_settings SET setting_value=? WHERE setting_key=?", (marker, "usd_ngn_rate_applied"))
            q.execute("UPDATE payment_settings SET setting_value=? WHERE setting_key=?",
                      (PRICE_SCHEDULE_REVISION, "usd_price_schedule_revision"))

    def save_payment_configuration(self, values: dict) -> None:
        cleaned: dict[str, str] = {}
        if "payment_method" in values:
            method = values["payment_method"]
            if not isinstance(method, str) or method not in PAYMENT_METHODS:
                raise ValueError("Choose bank transfer or Telegram Stars")
            cleaned["payment_method"] = method
        for key in ("ngn_bank", "usd_bank"):
            if key not in values:
                continue
            val = str(values[key]).strip()
            if len(val) > 1500:
                raise ValueError("Bank details must be at most 1,500 characters per currency")
            cleaned[key] = val
        for code in PLANS:
            if code == "free":
                continue
            key = f"usd_{code}"
            if key not in values:
                continue
            val = str(values[key]).strip()
            cleaned[key] = str(amount(val)) if val else ""
        with self.db.transaction(write=True) as q:
            for key, val in cleaned.items():
                q.execute(self.db.ignore_insert + " INTO payment_settings(setting_key, setting_value) VALUES (?, ?)", (key, val))
                q.execute("UPDATE payment_settings SET setting_value=? WHERE setting_key=?", (val, key))

    def create_payment(self, user_id: int, plan_code: str, currency: str, request_id: str, *, channel: str = "telegram") -> dict:
        currency = currency.upper()
        if plan_code not in PLANS or plan_code == "free" or currency not in {"NGN", "USD"}:
            raise ValueError("Choose a paid plan and NGN or USD")
        with self.db.transaction(write=True) as q:
            user = q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
            if not user:
                raise ValueError("Account not found")
            if channel not in {"telegram", "website"}:
                raise ValueError("Invalid payment channel")
            if channel == "telegram" and selected_payment_method(q, for_update=self.db.for_update) != "bank":
                raise ValueError("Bank transfer is currently disabled. Send /pay for the available method.")
            existing = q.execute("SELECT * FROM payment_requests WHERE request_id=?", (request_id,)).fetchone()
            if existing:
                if existing["user_id"] != user_id:
                    raise ValueError("Payment request belongs to a different account")
                return dict(existing)
            rows = q.execute("SELECT setting_key, setting_value FROM payment_settings").fetchall()
            config = {row["setting_key"]: row["setting_value"] for row in rows}
            details = config.get(f"{currency.lower()}_bank", "")
            price = str(PLANS[plan_code].price_ngn) if currency == "NGN" else config.get(f"usd_{plan_code}", "")
            if not details or not price:
                raise ValueError(f"{currency} payment details or price are not configured yet. Please contact /admin.")
            reference = "CF-" + secrets.token_hex(6).upper()
            q.execute("""INSERT INTO payment_requests(reference, user_id, request_id, plan_code, currency,
                         expected_amount, bank_details, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'awaiting', ?)""",
                      (reference, user_id, request_id, plan_code, currency, str(amount(price)), details, _now()))
            return dict(q.execute("SELECT * FROM payment_requests WHERE reference=?", (reference,)).fetchone())

    def report_payment(self, user_id: int, reference: str, paid: object) -> dict:
        paid = amount(paid)
        with self.db.transaction(write=True) as q:
            other = linked_counterpart(q, user_id)
            row = q.execute("SELECT * FROM payment_requests WHERE reference=? AND user_id IN (?, ?)" + self.db.for_update,
                            (reference.upper(), user_id, other if other is not None else user_id)).fetchone()
            if not row:
                raise ValueError("Payment reference not found for your account")
            if row["status"] not in {"awaiting", "reported"}:
                raise ValueError("This payment has already been reviewed. Contact /admin if you need help.")
            q.execute("UPDATE payment_requests SET claimed_amount=?, status='reported', reported_at=? WHERE reference=?",
                      (str(paid), _now(), reference.upper()))
            return dict(q.execute("SELECT * FROM payment_requests WHERE reference=?", (reference.upper(),)).fetchone())

    def review_payment(self, reference: str, actor: str, *, approve: bool) -> dict:
        """After manual bank verification, atomically grant the plan once."""
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM payment_requests WHERE reference=?" + self.db.for_update,
                            (reference.upper(),)).fetchone()
            if not row or row["status"] != "reported":
                raise ValueError("This payment is not awaiting review")
            if approve and amount(row["claimed_amount"]) < amount(row["expected_amount"]):
                raise ValueError("The reported amount is below the price; review it with the customer before activating")
            now = datetime.now(timezone.utc)
            expiry = start = None
            if approve:
                # Lock the purchasing identity first so linking cannot race a payment review.
                customer = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update,
                                     (row["user_id"],)).fetchone()
                if not customer:
                    raise ValueError("Account not found")
                owner = subscription_owner(q, row["user_id"])
                if owner != row["user_id"]:
                    customer = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update,
                                         (owner,)).fetchone()
                now = datetime.now(timezone.utc)
                old_expiry = datetime.fromisoformat(customer["plan_expires_at"]) if customer["plan_expires_at"] else None
                if old_expiry and old_expiry.tzinfo is None:
                    old_expiry = old_expiry.replace(tzinfo=timezone.utc)
                start = max(now, old_expiry) if customer["plan_code"] == row["plan_code"] and old_expiry else now
                expiry = plan_expiry(PLANS[row["plan_code"]], start)
                q.execute("UPDATE customers SET plan_code=?, plan_expires_at=? WHERE user_id=?",
                          (row["plan_code"], expiry.isoformat(), owner))
                change_id = str(uuid.uuid4())
                q.execute("""INSERT INTO subscription_changes(change_id, user_id, plan_code, expires_at, recorded_at, source)
                             VALUES (?, ?, ?, ?, ?, ?)""", (change_id, owner, row["plan_code"],
                                                            expiry.isoformat(), now.isoformat(), f"verified {row['reference']}"))
                q.execute("INSERT INTO subscription_period_starts(change_id, starts_at) VALUES (?, ?)",
                          (change_id, start.isoformat()))
                channel = q.execute("SELECT channel FROM customer_channels WHERE user_id=?", (row["user_id"],)).fetchone()
                self.marketing.purchase(q, row["user_id"], "bank:" + row["reference"],
                                        channel=channel["channel"] if channel else "telegram",
                                        currency=row["currency"], amount=row["claimed_amount"])
            q.execute("UPDATE payment_requests SET status=?, reviewed_at=?, reviewed_by=? WHERE reference=?",
                      ("verified" if approve else "rejected", now.isoformat(), actor, row["reference"]))
            q.execute("INSERT INTO admin_actions(action_id, user_id, action, actor, details, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (str(uuid.uuid4()), row["user_id"], "verify_payment" if approve else "reject_payment",
                       actor, row["reference"], now.isoformat()))
        return {"reference": row["reference"], "user_id": row["user_id"], "plan_code": row["plan_code"],
                "status": "verified" if approve else "rejected",
                "expires_at": expiry.isoformat() if expiry else None,
                "starts_at": start.isoformat() if start else None, "reviewed_at": now.isoformat()}

    def payments(self) -> list[dict]:
        with self.db.transaction() as q:
            rows = q.execute("""SELECT p.reference, p.user_id, p.plan_code, p.currency, p.expected_amount,
                p.claimed_amount, p.status, p.created_at, p.reported_at, p.reviewed_at, c.full_name, c.email
                FROM payment_requests p JOIN customers c ON c.user_id=p.user_id
                ORDER BY CASE WHEN p.status='reported' THEN 0 WHEN p.status='awaiting' THEN 1 ELSE 2 END,
                p.created_at DESC LIMIT 300""").fetchall()
        combined = [dict(row) for row in rows] + self.stars.payments()
        combined.sort(key=lambda row: row["created_at"], reverse=True)
        combined.sort(key=lambda row: row["status"] not in {"reported", "review", "refunded"})
        return combined[:300]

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
            reported = q.execute("SELECT COUNT(*) AS total FROM payment_requests WHERE status='reported'").fetchone()["total"]
            reported += q.execute("SELECT COUNT(*) AS total FROM star_payments WHERE status IN ('review', 'refunded')").fetchone()["total"]
            unread = q.execute("SELECT COUNT(*) AS total FROM support_messages WHERE direction='in' AND read_at IS NULL").fetchone()["total"]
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
            user["active_plan"] = active_plan(user["plan_code"], expiry).name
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

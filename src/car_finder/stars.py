"""Telegram Stars invoices and atomic, idempotent plan activation."""

from __future__ import annotations

from datetime import datetime, timezone
import secrets
import uuid

from car_finder.database import Database
from car_finder.marketing import Marketing
from car_finder.payment_options import selected_payment_method
from car_finder.plans import PLANS, plan_expiry

TERMS_VERSION = "2026-11-v3"
PURCHASE_TERMS = (
    "Purchase terms\n\n"
    "Paid plans are prepaid in Telegram Stars. Tier 1 weekly lasts 7 days; monthly plans last one calendar month. "
    "Plans do not renew automatically.\n\n"
    "Buying the same active plan extends it: the new VIN allowance starts when the current paid period ends. "
    "Unused VIN checks expire at the end of each paid period and do not carry over. "
    "Changing plans starts the new plan immediately and replaces the remaining time on your old plan.\n\n"
    "Listings and vehicle history information depend on available sources; check vehicle details with the seller "
    "and obtain an independent inspection. VIN history checks require the history provider to be available "
    "and cover U.S. records, not Nigerian registration or theft records.\n\n"
    "For purchase issues, contact us with /paysupport. Telegram support cannot resolve purchases from this bot.\n\n"
    "After reading, tap /agree_terms to accept these terms and continue to /stars."
)


class StarsPayments:
    def __init__(self, database: Database):
        self.db = database
        self.marketing = Marketing(database)
        with self.db.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS payment_settings (
                setting_key VARCHAR(80) PRIMARY KEY, setting_value TEXT NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS star_invoices (
                payload VARCHAR(80) PRIMARY KEY, request_id VARCHAR(100) NOT NULL UNIQUE,
                user_id BIGINT NOT NULL, plan_code VARCHAR(32) NOT NULL,
                stars INTEGER NOT NULL, created_at VARCHAR(40) NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS star_purchase_terms (
                user_id BIGINT PRIMARY KEY, version VARCHAR(40) NOT NULL,
                presented_at VARCHAR(40) NOT NULL, accepted_at VARCHAR(40)
            )""")
            charge_type = "VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin" if database.mysql else "VARCHAR(255)"
            q.execute(f"""CREATE TABLE IF NOT EXISTS star_payments (
                charge_id {charge_type} PRIMARY KEY, invoice_payload VARCHAR(128) NOT NULL,
                user_id BIGINT NOT NULL, plan_code VARCHAR(32), currency VARCHAR(8) NOT NULL,
                stars INTEGER NOT NULL, status VARCHAR(20) NOT NULL, issue VARCHAR(200),
                expires_at VARCHAR(40), created_at VARCHAR(40) NOT NULL, refunded_at VARCHAR(40)
            )""")

    def present_terms(self, user_id: int) -> None:
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM star_purchase_terms WHERE user_id=?" + self.db.for_update,
                            (user_id,)).fetchone()
            now = datetime.now(timezone.utc).isoformat()
            if not row:
                q.execute("INSERT INTO star_purchase_terms(user_id, version, presented_at) VALUES (?, ?, ?)",
                          (user_id, TERMS_VERSION, now))
            elif row["version"] != TERMS_VERSION:
                q.execute("UPDATE star_purchase_terms SET version=?, presented_at=?, accepted_at=NULL WHERE user_id=?",
                          (TERMS_VERSION, now, user_id))

    def accept_terms(self, user_id: int) -> bool:
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM star_purchase_terms WHERE user_id=?" + self.db.for_update,
                            (user_id,)).fetchone()
            if not row or row["version"] != TERMS_VERSION:
                return False
            if not row["accepted_at"]:
                q.execute("UPDATE star_purchase_terms SET accepted_at=? WHERE user_id=?",
                          (datetime.now(timezone.utc).isoformat(), user_id))
            return True

    def accepted_terms(self, user_id: int) -> bool:
        with self.db.transaction() as q:
            row = q.execute("SELECT accepted_at FROM star_purchase_terms WHERE user_id=? AND version=?",
                            (user_id, TERMS_VERSION)).fetchone()
            return bool(row and row["accepted_at"])

    def create_invoice(self, user_id: int, plan_code: str, request_id: str) -> dict:
        plan = PLANS.get(plan_code)
        if not plan or not plan.price_stars:
            raise ValueError("Choose a paid plan from /stars.")
        with self.db.transaction(write=True) as q:
            user = q.execute("SELECT user_id FROM customers WHERE user_id=?" + self.db.for_update,
                             (user_id,)).fetchone()
            if not user:
                raise ValueError("Account not found.")
            if selected_payment_method(q, for_update=self.db.for_update) != "stars":
                raise ValueError("Telegram Stars payments are currently disabled. Send /pay for the available method.")
            consent = q.execute("SELECT accepted_at FROM star_purchase_terms WHERE user_id=? AND version=?",
                                (user_id, TERMS_VERSION)).fetchone()
            if not consent or not consent["accepted_at"]:
                raise ValueError("Please read and accept /terms before buying a plan.")
            row = q.execute("SELECT * FROM star_invoices WHERE request_id=?", (request_id,)).fetchone()
            if row:
                if row["user_id"] != user_id or row["plan_code"] != plan_code:
                    raise ValueError("Invoice request does not match this account.")
                return dict(row)
            payload = "cf_" + secrets.token_hex(16)
            q.execute("INSERT INTO star_invoices(payload, request_id, user_id, plan_code, stars, created_at) "
                      "VALUES (?, ?, ?, ?, ?, ?)", (payload, request_id, user_id, plan_code,
                                                    plan.price_stars, datetime.now(timezone.utc).isoformat()))
            return {"payload": payload, "request_id": request_id, "user_id": user_id,
                    "plan_code": plan_code, "stars": plan.price_stars}

    def validate_checkout(self, query: dict, allowed_user_ids: frozenset[int] = frozenset()) -> bool:
        sender = query.get("from")
        user_id = sender.get("id") if isinstance(sender, dict) else None
        payload = query.get("invoice_payload")
        if (type(user_id) is not int or not isinstance(payload, str) or len(payload) > 128 or
                query.get("currency") != "XTR" or type(query.get("total_amount")) is not int or
                (allowed_user_ids and user_id not in allowed_user_ids)):
            return False
        with self.db.transaction() as q:
            if selected_payment_method(q) != "stars":
                return False
            row = q.execute("""SELECT i.*, c.registration_state, b.user_id AS blocked
                FROM star_invoices i JOIN customers c ON c.user_id=i.user_id
                LEFT JOIN customer_blocks b ON b.user_id=i.user_id WHERE i.payload=?""", (payload,)).fetchone()
            if (not row or row["user_id"] != user_id or row["stars"] != query["total_amount"] or
                    row["registration_state"] != "complete" or row["blocked"] is not None or
                    row["plan_code"] not in PLANS or PLANS[row["plan_code"]].price_stars != row["stars"]):
                return False
            consent = q.execute("SELECT accepted_at FROM star_purchase_terms WHERE user_id=? AND version=?",
                                (user_id, TERMS_VERSION)).fetchone()
            if not consent or not consent["accepted_at"]:
                return False
            paid = q.execute("SELECT charge_id FROM star_payments WHERE invoice_payload=? AND status IN ('paid', 'refunded', 'refund_reviewed')",
                             (payload,)).fetchone()
            return not bool(paid)

    def complete(self, user_id: int, payment: dict) -> dict:
        """Record the charge and grant access in the same transaction, once per charge."""
        charge = payment.get("telegram_payment_charge_id")
        payload = payment.get("invoice_payload")
        currency = payment.get("currency")
        stars = payment.get("total_amount")
        if (not isinstance(charge, str) or not 1 <= len(charge) <= 255 or
                not isinstance(payload, str) or len(payload) > 128 or
                not isinstance(currency, str) or len(currency) > 8 or type(stars) is not int or stars < 0):
            raise ValueError("Malformed Telegram payment receipt")
        with self.db.transaction(write=True) as q:
            invoice = q.execute("SELECT * FROM star_invoices WHERE payload=?" + self.db.for_update,
                                (payload,)).fetchone()
            existing = q.execute("SELECT * FROM star_payments WHERE charge_id=?" + self.db.for_update,
                                 (charge,)).fetchone()
            if existing:
                if (existing["user_id"] == user_id and existing["invoice_payload"] == payload and
                        existing["currency"] == currency and existing["stars"] == stars):
                    result = dict(existing)
                    period = q.execute("""SELECT p.starts_at FROM subscription_changes c
                        JOIN subscription_period_starts p ON p.change_id=c.change_id
                        WHERE c.user_id=? AND c.source='telegram_stars' AND c.recorded_at=? AND c.expires_at=?""",
                        (user_id, existing["created_at"], existing["expires_at"])).fetchone()
                    result["starts_at"] = period["starts_at"] if period else None
                    return result
                return {"charge_id": charge, "user_id": user_id, "status": "review",
                        "issue": "Payment reference does not match the recorded charge"}
            now = datetime.now(timezone.utc)
            plan_code = invoice["plan_code"] if invoice else None
            issue = None
            if not invoice:
                issue = "Unknown invoice"
            elif invoice["user_id"] != user_id:
                issue = "Invoice belongs to another customer"
            elif currency != "XTR" or stars != invoice["stars"]:
                issue = "Payment amount or currency does not match invoice"
            elif plan_code not in PLANS or plan_code == "free":
                issue = "Unknown plan"
            customer = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update,
                                 (user_id,)).fetchone()
            if not customer:
                issue = "Account not found"
            expiry = start = None
            if not issue:
                now = datetime.now(timezone.utc)
                old_expiry = datetime.fromisoformat(customer["plan_expires_at"]) if customer["plan_expires_at"] else None
                if old_expiry and old_expiry.tzinfo is None:
                    old_expiry = old_expiry.replace(tzinfo=timezone.utc)
                start = max(now, old_expiry) if customer["plan_code"] == plan_code and old_expiry else now
                expiry = plan_expiry(PLANS[plan_code], start).isoformat()
                q.execute("UPDATE customers SET plan_code=?, plan_expires_at=? WHERE user_id=?", (plan_code, expiry, user_id))
                change_id = str(uuid.uuid4())
                q.execute("""INSERT INTO subscription_changes(change_id, user_id, plan_code, expires_at, recorded_at, source)
                    VALUES (?, ?, ?, ?, ?, ?)""", (change_id, user_id, plan_code, expiry,
                                                    now.isoformat(), "telegram_stars"))
                q.execute("INSERT INTO subscription_period_starts(change_id, starts_at) VALUES (?, ?)",
                          (change_id, start.isoformat()))
            status = "review" if issue else "paid"
            q.execute("""INSERT INTO star_payments(charge_id, invoice_payload, user_id, plan_code, currency, stars,
                        status, issue, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                      (charge, payload, user_id, plan_code, currency, stars, status, issue, expiry, now.isoformat()))
            if status == "paid":
                self.marketing.purchase(q, user_id, "stars:" + charge, channel="telegram", currency="XTR", amount=str(stars))
            return {"charge_id": charge, "user_id": user_id, "plan_code": plan_code,
                    "status": status, "issue": issue, "expires_at": expiry,
                    "starts_at": start.isoformat() if start else None, "created_at": now.isoformat()}

    def mark_refunded(self, user_id: int, payment: dict) -> bool:
        """Record Telegram refund notices; later plan changes require an operator review."""
        charge = payment.get("telegram_payment_charge_id")
        if not isinstance(charge, str) or not 1 <= len(charge) <= 255:
            raise ValueError("Malformed Telegram refund receipt")
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM star_payments WHERE charge_id=?" + self.db.for_update, (charge,)).fetchone()
            if not row or row["user_id"] != user_id:
                return False
            if row["status"] not in {"refunded", "refund_reviewed"}:
                q.execute("UPDATE star_payments SET status='refunded', issue=?, refunded_at=? WHERE charge_id=?",
                          ("Refunded; review plan access", datetime.now(timezone.utc).isoformat(), charge))
                self.marketing.reverse_purchase(q, "stars:" + charge)
            return True

    def payments(self) -> list[dict]:
        with self.db.transaction() as q:
            rows = q.execute("""SELECT p.*, c.full_name, c.email, i.stars AS expected_stars
                FROM star_payments p LEFT JOIN customers c ON c.user_id=p.user_id
                LEFT JOIN star_invoices i ON i.payload=p.invoice_payload
                ORDER BY p.created_at DESC LIMIT 300""").fetchall()
        return [{"reference": row["charge_id"], "user_id": row["user_id"], "plan_code": row["plan_code"],
                 "currency": row["currency"], "expected_amount": row["expected_stars"] or row["stars"],
                 "claimed_amount": row["stars"], "status": row["status"], "created_at": row["created_at"],
                 "reported_at": row["refunded_at"], "full_name": row["full_name"], "email": row["email"],
                 "issue": row["issue"]} for row in rows]

    def acknowledge_issue(self, charge_id: str, actor: str) -> None:
        with self.db.transaction(write=True) as q:
            row = q.execute("SELECT * FROM star_payments WHERE charge_id=?" + self.db.for_update,
                            (charge_id,)).fetchone()
            if not row or row["status"] not in {"review", "refunded"}:
                raise ValueError("This Stars payment is not awaiting review")
            status = "reviewed" if row["status"] == "review" else "refund_reviewed"
            q.execute("UPDATE star_payments SET status=? WHERE charge_id=?", (status, charge_id))
            q.execute("INSERT INTO admin_actions(action_id, user_id, action, actor, details, created_at) "
                      "VALUES (?, ?, ?, ?, ?, ?)", (str(uuid.uuid4()), row["user_id"], "review_stars", actor,
                                                    charge_id, datetime.now(timezone.utc).isoformat()))

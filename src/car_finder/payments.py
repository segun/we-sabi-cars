"""One-time Bachs purchases. Only a verified webhook can fulfil a local order."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import ipaddress
import logging
import re
from urllib.parse import urlsplit
from uuid import uuid4

from bachs import Bachs, BachsApiError, BachsWebhookError, webhooks

from car_finder.account_links import subscription_owner
from car_finder.config import website_public_origin
from car_finder.plans import PLANS, VIN_PRICE_USD
from car_finder.subscription_upgrades import (
    UpgradeConflict, activate_upgrade, create_upgrade_quote, last_paid_end, queue_plan, quote_details, utc, valid_upgrade,
)

log = logging.getLogger(__name__)
VIN = "vin_check"
PRICES = {code: plan.price_usd for code, plan in PLANS.items() if plan.price_usd} | {VIN: VIN_PRICE_USD}
SANDBOX_PRODUCTS = {
    "tier1_weekly": "prod_040cf5eddba9445f9914",
    "tier1_monthly": "prod_5dbfe5ada1894ca69877",
    "tier2_monthly": "prod_33e0dcc63efd4ea385ad",
    "tier3_monthly": "prod_62ef665ab7f94ee4aba0",
    VIN: "prod_aa3e285b29fb4a6f9b3b",
}
SUCCESS = {"checkout.completed", "collection.succeeded"}
EVENTS = SUCCESS | {"checkout.expired", "collection.failed"}


class PaymentsUnavailable(Exception):
    pass


@dataclass(frozen=True)
class BachsSettings:
    environment: str
    api_key: str = field(repr=False)
    secret: str = field(repr=False)
    products: dict[str, str]

    @classmethod
    def from_env(cls, env):
        mode = env.get("BACHS_ENVIRONMENT", "").strip()
        key = env.get("BACHS_API_KEY", "").strip()
        secret = env.get("BACHS_WEBHOOK_SECRET", "").strip()
        if not mode or mode == "disabled" or not key or not secret:
            log.warning("Bachs checkout disabled. Configure the environment, API key and signing secret.")
            return None
        prefix = {"sandbox": "sk_sandbox_", "production": "sk_live_"}.get(mode)
        defaults = SANDBOX_PRODUCTS if mode == "sandbox" else {}
        products = {code: env.get("BACHS_PRODUCT_" + code.upper(), "").strip() or defaults.get(code, "")
                    for code in PRICES}
        if (not prefix or not key.startswith(prefix) or len(set(products.values())) != len(PRICES)
                or any(not re.fullmatch(r"prod_[A-Za-z0-9_-]+", value) for value in products.values())
                or (mode == "production" and set(products.values()).intersection(SANDBOX_PRODUCTS.values()))):
            raise ValueError("Check the Bachs environment, API key type and product IDs.")
        return cls(mode, key, secret, products)


def initialize_payments(db):
    with db.transaction(write=True) as q:
        index = ", INDEX bachs_customer (user_id, environment, code, created_at)" if db.mysql else ""
        q.execute(f"""CREATE TABLE IF NOT EXISTS bachs_orders (
            reference VARCHAR(40) PRIMARY KEY, user_id BIGINT NOT NULL, environment VARCHAR(12) NOT NULL,
            code VARCHAR(32) NOT NULL, product_id VARCHAR(100) NOT NULL, kind VARCHAR(16) NOT NULL,
            amount VARCHAR(32) NOT NULL, currency VARCHAR(3) NOT NULL, status VARCHAR(16) NOT NULL,
            idempotency_key VARCHAR(40) NOT NULL UNIQUE, checkout_id VARCHAR(120) UNIQUE, checkout_url TEXT,
            created_at VARCHAR(40) NOT NULL, expires_at VARCHAR(40) NOT NULL, paid_at VARCHAR(40),
            starts_at VARCHAR(40), ends_at VARCHAR(40), payment_id VARCHAR(120) UNIQUE,
            charged_amount VARCHAR(32), charged_currency VARCHAR(64), fee_usd VARCHAR(32){index}
        )""")
        if db.mysql:
            # The charge can use an asset and network (e.g. BNB_BEP20), while
            # the original order stays denominated in its three-letter currency.
            short = q.execute("""SELECT COUNT(*) AS total FROM information_schema.columns
                WHERE table_schema=DATABASE() AND table_name='bachs_orders'
                AND column_name='charged_currency' AND data_type='varchar'
                AND character_maximum_length<64""").fetchone()["total"]
            if short:
                q.execute("ALTER TABLE bachs_orders MODIFY COLUMN charged_currency VARCHAR(64) NULL")
        else:
            q.execute("CREATE INDEX IF NOT EXISTS bachs_customer ON bachs_orders(user_id, environment, code, created_at)")
        q.execute("""CREATE TABLE IF NOT EXISTS bachs_events (
            event_id VARCHAR(128) PRIMARY KEY, reference VARCHAR(40) NOT NULL,
            event_type VARCHAR(40) NOT NULL, processed_at VARCHAR(40) NOT NULL
        )""")


def _redirects(origin: str, reference: str) -> dict:
    host = urlsplit(origin).hostname
    if host == "localhost" or "." not in host or host.endswith((".local", ".test", ".localhost")):
        return {}
    try:
        if not ipaddress.ip_address(host).is_global:
            return {}
    except ValueError:
        pass
    return {"success_url": f"{origin}/chat#order={reference}",
            "cancel_url": f"{origin}/chat#cancel={reference}"}


def _matches(checkout, order) -> bool:
    try:
        return (checkout.reference == order["reference"] and checkout.currency == order["currency"]
                and Decimal(checkout.amount or "") == Decimal(order["amount"]))
    except InvalidOperation:
        return False


def _now():
    return datetime.now(timezone.utc)


class Payments:
    def __init__(self, accounts, settings: BachsSettings | None, origin: str, *, vin_enabled=True):
        self.accounts = accounts
        self.db = accounts.db
        self.settings = settings
        self.origin = website_public_origin(origin)
        self.vin_enabled = vin_enabled
        initialize_payments(self.db)

    def _client(self):
        return Bachs(api_key=self.settings.api_key, environment=self.settings.environment, timeout=10)

    def _lock_customer(self, q, user_id):
        # Match account linking's lock order, including a link made after checkout started.
        customer = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update, (user_id,)).fetchone()
        owner = subscription_owner(q, user_id, lock=True)
        if owner != user_id:
            customer = q.execute("SELECT * FROM customers WHERE user_id=?" + self.db.for_update, (owner,)).fetchone()
        if not customer:
            raise ValueError("Account not found.")
        return owner, customer

    @staticmethod
    def _public(order):
        result = {key: order[key] for key in ("reference", "code", "kind", "amount", "currency",
                                             "status", "expires_at", "starts_at", "ends_at")}
        if result["status"] in {"quoted", "pending", "failed", "checking"} and utc(result["expires_at"]) <= _now():
            result["status"] = "expired"
        if result["status"] in {"pending", "failed"} and order["checkout_url"]:
            result["url"] = order["checkout_url"]
        return result

    def _own(self, q, user_id, reference, *, lock=False):
        if not self.settings:
            raise PaymentsUnavailable
        if not isinstance(reference, str) or not re.fullmatch(r"[a-f0-9]{32}", reference):
            raise ValueError("Invalid order.")
        order = q.execute("SELECT * FROM bachs_orders WHERE reference=? AND user_id=? AND environment=?" +
                          (self.db.for_update if lock else ""),
                          (reference, user_id, self.settings.environment)).fetchone()
        if not order:
            raise ValueError("Order not found.")
        return order

    def status(self, user_id, reference):
        with self.db.transaction() as q:
            return self._public(self._own(q, user_id, reference))

    def history(self, user_id):
        if not self.settings:
            return []
        with self.db.transaction() as q:
            rows = q.execute("""SELECT * FROM bachs_orders WHERE user_id=? AND environment=?
                AND status!='quoted' ORDER BY created_at DESC LIMIT 10""",
                (user_id, self.settings.environment)).fetchall()
        return [{"reference": row["reference"], "code": row["code"], "amount": row["amount"],
                 "status": self._public(row)["status"], "created_at": row["created_at"]} for row in rows]

    def quote(self, user_id, code):
        if not self.settings:
            raise PaymentsUnavailable
        if not isinstance(code, str) or code not in PRICES or (code == VIN and not self.vin_enabled):
            raise ValueError("This product is unavailable.")
        with self.db.transaction(write=True) as q:
            owner, customer = self._lock_customer(q, user_id)
            now = _now()
            existing = q.execute("""SELECT * FROM bachs_orders WHERE user_id=? AND environment=? AND code=?
                AND (status IN ('creating','uncertain') OR (status IN ('pending','failed','quoted','checking') AND expires_at>?))
                ORDER BY created_at DESC LIMIT 1""" + self.db.for_update,
                (user_id, self.settings.environment, code, now.isoformat())).fetchone()
            if existing:
                return self._public(existing)
            reference = uuid4().hex
            price = PRICES[code]
            expires = now + timedelta(minutes=10)
            start = end = None
            kind = "vin" if code == VIN else "plan"
            if code != VIN:
                upgrade = create_upgrade_quote(q, self.accounts, owner, customer, code, "USD", PRICES,
                                                reference, now)
                if upgrade:
                    kind = "upgrade"
                    price = Decimal(upgrade["amount"])
                    end = upgrade["periods"][-1]["ends_at"]
                    expires = min(expires, utc(upgrade["period_end"]))
                else:
                    last_end = last_paid_end(q, owner, customer, now)
                    if last_end > now:
                        kind, start = "queued", last_end.isoformat()
            q.execute("""INSERT INTO bachs_orders (reference,user_id,environment,code,product_id,kind,amount,
                currency,status,idempotency_key,created_at,expires_at,starts_at,ends_at)
                VALUES (?,?,?,?,?,?,?,'USD','quoted',?,?,?,?,?)""",
                (reference, user_id, self.settings.environment, code, self.settings.products[code], kind, str(price),
                 str(uuid4()), now.isoformat(), expires.isoformat(), start, end))
            return self._public(self._own(q, user_id, reference))

    def checkout(self, user_id, reference):
        with self.db.transaction(write=True) as q:
            owner, customer = self._lock_customer(q, user_id)
            order = self._own(q, user_id, reference, lock=True)
            public = self._public(order)
            if public["status"] not in {"quoted", "checking"}:
                return public
            if public["status"] == "quoted":
                now = _now()
                minutes = 30
                item = {"product_id": order["product_id"], "quantity": 1}
                if order["kind"] == "upgrade":
                    quote = quote_details(q, reference)
                    if not valid_upgrade(q, self.accounts, owner, customer, quote, now):
                        return self._expire(q, public)
                    minutes = min(minutes, int((utc(quote["period_end"]) - now).total_seconds() // 60))
                    if minutes < 1:
                        return self._expire(q, public)
                    item["pricing"] = {"price_type": "fixed", "amount": order["amount"]}
                elif order["code"] != VIN:
                    last_end = last_paid_end(q, owner, customer, now)
                    if (last_end if last_end > now else None) != utc(order["starts_at"]):
                        return self._expire(q, public)
                # This transition permits only one outbound write, even across separate browser tabs.
                q.execute("UPDATE bachs_orders SET status='creating' WHERE reference=?", (reference,))
        if public["status"] == "quoted":
            self._create_session(order, item, minutes)
        return self._verify_session(user_id, reference)

    @staticmethod
    def _expire(q, order):
        q.execute("UPDATE bachs_orders SET status='expired' WHERE reference=?", (order["reference"],))
        return order | {"status": "expired"}

    def _create_session(self, order, item, minutes):
        reference = order["reference"]
        try:
            with self._client() as client:
                session = client.checkout_sessions.create(
                    product_cart=[item], reference=reference, idempotency_key=order["idempotency_key"],
                    expires_in_minutes=minutes, **_redirects(self.origin, reference))
            url = urlsplit(session.checkout_url)
            host = "sandbox-checkout.bachs.io" if self.settings.environment == "sandbox" else "checkout.bachs.io"
            if (session.reference != reference or url.scheme != "https" or url.netloc != host
                    or not url.path.startswith("/c/")):
                raise PaymentsUnavailable
            expires = utc(session.expires_at).isoformat()
        except Exception as exc:
            # A lost response may still have created a checkout. Block another write until reconciled.
            rejected = isinstance(exc, BachsApiError) and not exc.outcome_unknown and 400 <= exc.status_code < 500
            status = "rejected" if rejected else "uncertain"
            log.warning("Bachs checkout %s (%s)", status, type(exc).__name__, extra={"details": {"order": reference}})
            with self.db.transaction(write=True) as q:
                q.execute("UPDATE bachs_orders SET status=? WHERE reference=? AND status='creating'", (status, reference))
            raise PaymentsUnavailable from None
        # Save the provider ID before any follow-up I/O. Failed reads can safely retry without a new session.
        with self.db.transaction(write=True) as q:
            q.execute("""UPDATE bachs_orders SET checkout_id=?, checkout_url=?, expires_at=?, status='checking'
                WHERE reference=? AND status='creating'""", (session.checkout_id, session.checkout_url, expires, reference))

    def _verify_session(self, user_id, reference):
        with self.db.transaction() as q:
            order = self._own(q, user_id, reference)
        if order["status"] != "checking":
            return self._public(order)
        try:
            with self._client() as client:
                checkout = client.checkout_sessions.get(order["checkout_id"])
            if checkout.checkout_id != order["checkout_id"] or not _matches(checkout, order):
                raise PaymentsUnavailable
        except Exception as exc:
            log.warning("Bachs checkout verification failed (%s)", type(exc).__name__,
                        extra={"details": {"order": reference}})
            raise PaymentsUnavailable from None
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE bachs_orders SET status='pending' WHERE reference=? AND status='checking'", (reference,))
            return self._public(self._own(q, user_id, reference))

    def webhook(self, raw, headers):
        if not self.settings:
            raise PaymentsUnavailable
        if not any(name.lower() == "x-bachs-signature-v2" for name in headers):
            raise BachsWebhookError("Missing V2 signature.")
        event = webhooks.construct_event(raw, headers, self.settings.secret)
        kind, data = event.type, event.data
        if kind not in EVENTS:
            return
        reference, checkout_id = data.get("reference"), data.get("checkout_id")
        if reference is not None and not isinstance(reference, str):
            return
        if not isinstance(checkout_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", checkout_id):
            return
        with self.db.transaction() as q:
            if q.execute("SELECT 1 FROM bachs_events WHERE event_id=?", (event.id,)).fetchone():
                return
            order = q.execute("""SELECT * FROM bachs_orders WHERE environment=? AND
                (checkout_id=? OR (checkout_id IS NULL AND reference=?))""",
                (self.settings.environment, checkout_id, reference)).fetchone()
        if not order or order["status"] in {"quoted", "rejected"} or (reference and reference != order["reference"]):
            return
        reference = order["reference"]
        checkout = None
        if kind in SUCCESS and order["status"] not in {"paid", "review"}:
            with self._client() as client:
                checkout = client.checkout_sessions.get(checkout_id)
            # The API returns "succeeded" for card payments. Bachs also documents "paid".
            if (checkout.checkout_id != checkout_id or checkout.status != "completed"
                    or checkout.payment_status not in {"paid", "succeeded"}):
                # Bachs can send collection.succeeded before the checkout read model catches up.
                raise PaymentsUnavailable
        with self.db.transaction(write=True) as q:
            owner, customer = self._lock_customer(q, order["user_id"])
            order = self._own(q, order["user_id"], reference, lock=True)
            if order["checkout_id"] and order["checkout_id"] != checkout_id:
                return
            now = _now()
            if not q.execute(self.db.ignore_insert + """ INTO bachs_events(event_id,reference,event_type,processed_at)
                VALUES (?,?,?,?)""", (event.id, reference, kind, now.isoformat())).rowcount:
                return
            if order["status"] in {"paid", "review"}:
                return
            if kind not in SUCCESS:
                if order["status"] != "expired" and (kind == "checkout.expired" or order["status"] == "pending"):
                    status = "expired" if kind == "checkout.expired" else "failed"
                    q.execute("UPDATE bachs_orders SET status=?, checkout_id=? WHERE reference=?",
                              (status, checkout_id, reference))
                return
            if not _matches(checkout, order):
                raise PaymentsUnavailable
            charge = checkout.charge
            paid_at = utc(checkout.completed_at or event.created_at)
            if charge and (charge.status not in {"succeeded", "accepted"} or
                           (charge.currency == order["currency"] and Decimal(charge.amount) != Decimal(order["amount"])) or
                           (charge.checkout_id and charge.checkout_id != checkout_id)):
                raise PaymentsUnavailable
            result = self._fulfil(q, order, owner, customer, now, paid_at)
            status = "paid" if result is not None else "review"
            result = result or {}
            q.execute("""UPDATE bachs_orders SET status=?, checkout_id=?, checkout_url=NULL, paid_at=?, starts_at=?,
                ends_at=?, payment_id=?, charged_amount=?, charged_currency=?, fee_usd=? WHERE reference=?""",
                (status, checkout_id, paid_at.isoformat(), result.get("starts_at"),
                 result.get("final_expires_at", result.get("expires_at")),
                 charge.payment_id if charge else None, charge.amount if charge else None,
                 charge.currency if charge else checkout.billing_currency, charge.fee_usd if charge else None, reference))
            if status == "paid":
                self.accounts.marketing.purchase(q, order["user_id"], "bachs:" + reference,
                                                 channel="website", currency="USD", amount=order["amount"])

    def _fulfil(self, q, order, owner, customer, now, paid_at):
        reference, code = order["reference"], order["code"]
        if code == VIN:
            q.execute("INSERT INTO vin_credits(order_id,user_id,created_at) VALUES (?,?,?)",
                      (reference, owner, now.isoformat()))
            return {}
        source = "verified bachs:" + reference
        if order["kind"] != "upgrade":
            return queue_plan(q, owner, customer, code, now, source)
        quote = quote_details(q, reference)
        if not quote or quote["amount"] != order["amount"] or quote["to_plan"] != code:
            raise PaymentsUnavailable
        try:
            return activate_upgrade(q, self.accounts, owner, customer, quote, now, source,
                                    preserve_quoted_time=True, reported_at=paid_at)
        except UpgradeConflict:
            # A concurrent admin grant or a late payment may have invalidated the quoted periods.
            log.warning("Paid upgrade needs reconciliation", extra={"details": {"order": reference}})
            return None

"""Provider fixtures with real V2 signing and isolated order storage."""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from car_finder.payments import BachsSettings, Payments, SANDBOX_PRODUCTS


SETTINGS = BachsSettings("sandbox", "sk_sandbox_test", "test-webhook-secret", SANDBOX_PRODUCTS)


def seed_legacy(accounts, user, code, expiry):
    """Reproduce the base records that predate search-only subscriptions."""
    with accounts.db.transaction(write=True) as q:
        previous = q.execute("SELECT plan_code,plan_expires_at FROM customers WHERE user_id=?", (user,)).fetchone()
        now = datetime.now(timezone.utc)
        start = now
        if previous["plan_code"] == code and previous["plan_expires_at"]:
            start = max(now, datetime.fromisoformat(previous["plan_expires_at"]))
        change = str(uuid4())
        q.execute("UPDATE customers SET plan_code=?,plan_expires_at=? WHERE user_id=?", (code, expiry.isoformat(), user))
        q.execute("INSERT INTO subscription_changes VALUES (?,?,?,?,?,?)",
                  (change, user, code, expiry.isoformat(), now.isoformat(), "verified historical"))
        q.execute("INSERT INTO subscription_period_starts VALUES (?,?)", (change, start.isoformat()))


class Provider:
    def __init__(self, accounts, *, app=None, origin="https://nextline.chat"):
        self.payments = app.payments if app else Payments(accounts, SETTINGS, origin)
        self.payments.settings = SETTINGS
        self.client = MagicMock()
        self.payments._client = lambda: self.client
        self.sessions = self.client.__enter__.return_value.checkout_sessions
        self.sessions.create.side_effect = self._create
        self.checkouts = {}
        self.sessions.get.side_effect = lambda key: self.checkouts[key]

    def _create(self, **params):
        reference = params["reference"]
        key = "chk_" + reference
        with self.payments.db.transaction() as q:
            order = q.execute("SELECT * FROM bachs_orders WHERE reference=?", (reference,)).fetchone()
        assert order["status"] == "creating" and params["idempotency_key"] == order["idempotency_key"]
        assert "billing_currency" not in params
        item, = params["product_cart"]
        assert item["product_id"] == SANDBOX_PRODUCTS[order["code"]] and item["quantity"] == 1
        if order["kind"] == "upgrade":
            assert item["pricing"] == {"price_type":"fixed", "amount":order["amount"]}
        else:
            assert "pricing" not in item
        now = datetime.now(timezone.utc)
        obj = SimpleNamespace(checkout_id=key, reference=reference, status="open", currency="USD",
                              amount=order["amount"], payment_status="unpaid", charge=None, completed_at=None,
                              billing_currency=None, checkout_url="https://sandbox-checkout.bachs.io/c/" + reference,
                              expires_at=(now + timedelta(minutes=params["expires_in_minutes"])).isoformat())
        self.checkouts[key] = obj
        return obj

    def begin(self, user, code):
        order = self.payments.quote(user, code)
        return self.payments.checkout(user, order["reference"])

    def complete(self, order, *, at=None):
        ref = order["reference"]
        obj = self.checkouts["chk_" + ref]
        obj.status, obj.payment_status = "completed", "succeeded"
        obj.completed_at = (at or datetime.now(timezone.utc)).isoformat()
        obj.charge = SimpleNamespace(status="succeeded", checkout_id=obj.checkout_id, payment_id="ch_" + ref,
                                     amount=obj.amount, currency=obj.currency, fee_usd="0.65")
        return obj

    def signed(self, order, kind="checkout.completed", *, event_id=None, timestamp=None, **data):
        reference = order["reference"]
        raw = json.dumps({"id":event_id or uuid4().hex, "type":kind, "organization_id":"acct_test",
                          "created_at":datetime.now(timezone.utc).isoformat(),
                          "data":{"checkout_id":"chk_" + reference, "reference":reference, **data}}).encode()
        stamp = str(timestamp or int(time.time()))
        sig = hmac.new(SETTINGS.secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
        return raw, {"X-Bachs-Signature-V2":f"t={stamp},v1=bad,v1={sig}"}

    def notify(self, order, kind="checkout.completed", **kwargs):
        self.payments.webhook(*self.signed(order, kind, **kwargs))

    def pay(self, user, code):
        order = self.begin(user, code)
        self.complete(order)
        self.notify(order)
        return self.payments.status(user, order["reference"])

"""Local sandbox testing when the app key cannot run the Bachs CLI listener.

The provider still hosts checkout. Only the webhook transport is simulated.
The normal handler verifies each signed test event and independently retrieves
the checkout before granting anything. No browser input drives this worker.
"""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import secrets
import threading
from urllib.parse import urlsplit

from car_finder.config import website_public_origin
from car_finder.payments import BachsSettings, Payments


log = logging.getLogger(__name__)
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def local_checkout(payments: Payments) -> bool:
    return (payments.settings is not None and payments.settings.environment == "sandbox"
            and urlsplit(payments.origin).hostname in _LOOPBACK)


def website_bachs_settings(env) -> tuple[BachsSettings | None, bool]:
    """Use real webhook settings whenever a signing secret is provided."""
    if (env.get("BACHS_LOCAL_TEST_EVENTS", "").strip().lower() != "true"
            or env.get("BACHS_ENVIRONMENT", "").strip() != "sandbox"
            or env.get("BACHS_WEBHOOK_SECRET", "").strip()
            or not env.get("BACHS_API_KEY", "").strip().startswith("sk_sandbox_")):
        return BachsSettings.from_env(env), False
    origin = website_public_origin(env.get("WEBSITE_PUBLIC_URL", "https://nextline.chat"))
    if urlsplit(origin).hostname not in _LOOPBACK:
        return BachsSettings.from_env(env), False
    # The development signer lives only in this process, never in a file or
    # the browser. A restart invalidates its signatures.
    settings = BachsSettings.from_env(dict(env, BACHS_WEBHOOK_SECRET="local_test_" + secrets.token_hex(32)))
    return settings, True


def _deliver(payments: Payments, row, kind: str) -> None:
    now = datetime.now(timezone.utc)
    body = json.dumps({
        "id": f"local_sandbox_{row['reference']}_{kind}", "type": kind,
        "created_at": now.isoformat(), "organization_id": "local_sandbox",
        "data": {"checkout_id": row["checkout_id"], "reference": row["reference"]},
    }).encode()
    timestamp = str(int(now.timestamp()))
    signature = hmac.new(payments.settings.secret.encode(), timestamp.encode() + b"." + body,
                         hashlib.sha256).hexdigest()
    payments.webhook(body, {"X-Bachs-Signature-V2": f"t={timestamp},v1={signature}"})


def check_orders(payments: Payments, *, include_expired: bool = True) -> None:
    if (not local_checkout(payments)
            or not payments.settings.api_key.startswith("sk_sandbox_")
            or not payments.settings.secret.startswith("local_test_")):
        raise ValueError("Local test events require a loopback sandbox.")
    # Check recently expired sessions less often in case a payment arrived late.
    cutoff = datetime.now(timezone.utc)
    if include_expired:
        cutoff -= timedelta(hours=1)
    with payments.db.transaction() as q:
        rows = q.execute("""SELECT reference,checkout_id,status FROM bachs_orders
            WHERE environment='sandbox' AND checkout_id IS NOT NULL
            AND status IN ('checking','pending','failed','expired') AND expires_at>?
            AND (status!='expired' OR ?=1)
            ORDER BY created_at DESC""", (cutoff.isoformat(), int(include_expired))).fetchall()
    if not rows:
        return
    with payments._client() as client:
        for row in rows:
            try:
                checkout = client.checkout_sessions.get(row["checkout_id"])
                if checkout.checkout_id != row["checkout_id"] or checkout.reference != row["reference"]:
                    continue
                if checkout.status == "completed" and checkout.payment_status in {"paid", "succeeded"}:
                    _deliver(payments, row, "checkout.completed")
                elif checkout.status == "expired" and row["status"] != "expired":
                    _deliver(payments, row, "checkout.expired")
                elif checkout.payment_status == "failed" and row["status"] == "pending":
                    _deliver(payments, row, "collection.failed")
            except Exception as exc:
                log.warning("Local sandbox order check will retry (%s)", type(exc).__name__)


def start_test_events(payments: Payments) -> threading.Event:
    stop = threading.Event()

    def monitor():
        tick = 0
        while not stop.wait(5):
            try:
                check_orders(payments, include_expired=tick % 12 == 0)
            except Exception as exc:
                log.warning("Local sandbox monitor will retry (%s)", type(exc).__name__)
            tick += 1

    log.info("Checking Bachs sandbox sessions locally. Webhook deliveries are simulated.")
    threading.Thread(target=monitor, name="local-bachs", daemon=True).start()
    return stop

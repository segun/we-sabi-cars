from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from bachs import BachsApiError, BachsTimeoutError, BachsWebhookError

from car_finder.accounts import Accounts
from car_finder.database import Database
from car_finder.delivery import Delivery
from car_finder.local_bachs import check_orders, website_bachs_settings
from car_finder.management import Management
from car_finder.payments import BachsSettings, PaymentsUnavailable, SANDBOX_PRODUCTS
from car_finder.website_store import WebsiteStore
from payment_fixtures import Provider, seed_legacy


class BachsTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = Database(Path(root.name) / "checkout.db")
        self.accounts = Accounts(self.db)
        self.store = WebsiteStore(self.db)
        _, self.user = self.store.sign_in_verified("ada@example.com", "Ada")
        self.accounts.mark_verified_email(self.user, "ada@example.com", channel="website")
        self.provider = Provider(self.accounts)
        self.payments = self.provider.payments

    def test_key_and_product_environment_cannot_be_mixed(self):
        config = {"BACHS_ENVIRONMENT":"sandbox","BACHS_API_KEY":"sk_sandbox_testing","BACHS_WEBHOOK_SECRET":"secret"}
        self.assertIsNone(BachsSettings.from_env(config | {"BACHS_WEBHOOK_SECRET":""}))
        settings = BachsSettings.from_env(config)
        self.assertEqual(settings.products, SANDBOX_PRODUCTS)
        self.assertNotIn("secret", repr(settings))
        self.assertNotIn("sk_sandbox", repr(settings))
        with self.assertRaises(ValueError):
            BachsSettings.from_env(config | {"BACHS_ENVIRONMENT":"production"})
        with self.assertRaises(ValueError):
            BachsSettings.from_env(config | {"BACHS_ENVIRONMENT":"production","BACHS_API_KEY":"sk_live_testing"})

    def test_catalogue_checkout_and_ownership(self):
        _, other = self.store.sign_in_verified("other@example.com", "Other")
        for code, price in zip(SANDBOX_PRODUCTS, ("5.00","15.00","30.00","100.00","1.50"), strict=True):
            order = self.provider.begin(self.user, code)
            self.assertEqual(order["amount"], price)
            self.assertEqual(order["currency"], "USD")
            self.assertNotIn("product_id", order)
            params = self.provider.sessions.create.call_args.kwargs
            self.assertTrue(params["success_url"].startswith("https://nextline.chat/chat#order="))
            self.assertEqual(order, self.payments.checkout(self.user, order["reference"]))
            with self.assertRaises(ValueError):
                self.payments.status(other, order["reference"])
            with self.assertRaises(ValueError):
                self.payments.checkout(other, order["reference"])
        self.assertEqual(self.provider.sessions.create.call_count, 5)
        self.assertEqual(self.accounts.get(self.user).plan.code, "free")
        self.assertEqual(self.accounts.vin_credits(self.user), 0)
        for invalid in ("free", "prod_fake", "unknown", None, {}):
            with self.assertRaises(ValueError):
                self.payments.quote(self.user, invalid)

    def test_local_test_events_require_explicit_loopback_sandbox(self):
        env = {"BACHS_ENVIRONMENT": "sandbox", "BACHS_API_KEY": "sk_sandbox_testing",
               "WEBSITE_PUBLIC_URL": "http://localhost:8000", "BACHS_LOCAL_TEST_EVENTS": "true"}
        for override in ({"BACHS_LOCAL_TEST_EVENTS": "false"}, {"BACHS_ENVIRONMENT": "disabled"},
                         {"BACHS_ENVIRONMENT": "production", "BACHS_API_KEY": "sk_live_testing"},
                         {"BACHS_API_KEY": "sk_live_testing"}, {"WEBSITE_PUBLIC_URL": "https://nextline.chat"},
                         {"WEBSITE_PUBLIC_URL": "https://localhost.example.com"}):
            self.assertEqual(website_bachs_settings(env | override), (None, False))
        real, active = website_bachs_settings(env | {"BACHS_WEBHOOK_SECRET": "configured-secret"})
        self.assertFalse(active)
        self.assertEqual(real.secret, "configured-secret")
        self.payments.settings = real
        self.payments.origin = env["WEBSITE_PUBLIC_URL"]
        with self.assertRaises(ValueError):
            check_orders(self.payments)
        first, active = website_bachs_settings(env)
        self.assertTrue(active)
        self.assertNotEqual(first.secret, website_bachs_settings(env)[0].secret)
        self.assertNotIn(first.secret, repr(first))
        self.payments.settings = first
        self.payments.origin = "https://nextline.chat"
        with self.assertRaises(ValueError):
            check_orders(self.payments)
        self.provider.sessions.get.assert_not_called()

    def test_local_sandbox_checks_provider_and_retries_a_late_payment_once(self):
        self.payments.origin = "http://127.0.0.1:8000"
        self.payments.settings, active = website_bachs_settings({
            "BACHS_ENVIRONMENT": "sandbox", "BACHS_API_KEY": "sk_sandbox_testing",
            "WEBSITE_PUBLIC_URL": self.payments.origin, "BACHS_LOCAL_TEST_EVENTS": "true"})
        self.assertTrue(active)
        order = self.provider.begin(self.user, "vin_check")
        ref = order["reference"]
        self.assertNotIn("success_url", self.provider.sessions.create.call_args.kwargs)
        checkout = self.provider.checkouts["chk_" + ref]
        check_orders(self.payments)
        self.assertEqual(self.accounts.vin_credits(self.user), 0)
        checkout.payment_status = "failed"
        check_orders(self.payments)
        self.assertEqual(self.payments.status(self.user, ref)["status"], "failed")
        checkout.status = "expired"
        check_orders(self.payments)
        self.assertEqual(self.payments.status(self.user, ref)["status"], "expired")
        self.provider.complete(order)
        with self.assertRaises(BachsWebhookError):
            self.provider.notify(order)  # Signed by a different test secret.
        checkout.amount = "0.01"
        check_orders(self.payments)
        self.assertEqual(self.accounts.vin_credits(self.user), 0)
        checkout.amount = order["amount"]
        check_orders(self.payments, include_expired=False)
        self.assertEqual(self.accounts.vin_credits(self.user), 0)
        check_orders(self.payments)
        self.assertEqual(self.payments.status(self.user, ref)["status"], "paid")
        self.provider.sessions.get.reset_mock()
        check_orders(self.payments)
        self.provider.sessions.get.assert_not_called()
        self.assertEqual(self.accounts.vin_credits(self.user), 1)
        with self.db.transaction() as q:
            rows = q.execute("SELECT event_id FROM bachs_events WHERE reference=?", (ref,)).fetchall()
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["event_id"].startswith("local_sandbox_") for r in rows))

    def test_network_qualified_crypto_charge_after_failure_grants_one_search_period(self):
        order = self.provider.begin(self.user, "tier3_monthly")
        self.provider.notify(order, "collection.failed")
        self.assertEqual(self.payments.status(self.user, order["reference"])["status"], "failed")
        checkout = self.provider.complete(order)
        checkout.charge.currency = "BNB_BEP20"
        checkout.charge.amount = "0.23431195"
        self.provider.notify(order, "collection.succeeded")
        self.provider.notify(order, "checkout.completed")
        with self.db.transaction() as q:
            row = q.execute("SELECT status,amount,currency,charged_amount,charged_currency FROM bachs_orders").fetchone()
            self.assertEqual(tuple(row), ("paid", "100.00", "USD", "0.23431195", "BNB_BEP20"))
            self.assertEqual(q.execute("SELECT COUNT(*) FROM subscription_segments").fetchone()[0], 1)
            # SQLite ignores VARCHAR lengths. Check the declared width too, since MySQL enforces it.
            column = next(r for r in q.execute("PRAGMA table_info(bachs_orders)").fetchall()
                          if r["name"] == "charged_currency")
            self.assertEqual(column["type"], "VARCHAR(64)")
        self.assertEqual(self.accounts.vin_credits(self.user), 0)

    def test_concurrent_clicks_then_concurrent_notifications_fulfil_once(self):
        with ThreadPoolExecutor(6) as pool:
            quotes = list(pool.map(lambda _: self.payments.quote(self.user, "tier3_monthly"), range(6)))
            ref = quotes[0]["reference"]
            self.assertTrue(all(quote["reference"] == ref for quote in quotes))
            list(pool.map(lambda _: self.payments.checkout(self.user, ref), range(6)))
            self.provider.sessions.create.assert_called_once()
            self.provider.complete(quotes[0])
            events = [self.provider.signed(quotes[0], kind) for kind in ("collection.succeeded", "checkout.completed")]
            list(pool.map(lambda event: self.payments.webhook(*event), events * 3))
        with self.db.transaction() as q:
            self.assertEqual(q.execute("SELECT COUNT(*) FROM bachs_events").fetchone()[0], 2)
            self.assertEqual(q.execute("SELECT COUNT(*) FROM subscription_segments").fetchone()[0], 1)
        self.assertEqual(self.accounts.get(self.user).plan.code, "tier3_monthly")
        self.assertFalse(self.accounts.reserve_vin(self.user,"no-bundle"))
        self.assertNotIn("url", self.payments.status(self.user,ref))

    def test_signature_timestamp_and_mismatches_cannot_grant(self):
        order = self.provider.begin(self.user,"vin_check")
        checkout = self.provider.complete(order)
        raw, headers = self.provider.signed(order)
        for payload, signature in ((raw + b" ", headers), (raw, {}), self.provider.signed(order, timestamp=int(time.time())-310)):
            with self.assertRaises(BachsWebhookError):
                self.payments.webhook(payload, signature)
        self.provider.notify(order, reference="someone-else")
        self.provider.notify(order, checkout_id="unrelated")
        for key, value in (("checkout_id","wrong"), ("amount","0.01"), ("currency","NGN"),
                           ("reference","wrong"), ("payment_status","unpaid"), ("status","open")):
            previous = getattr(checkout,key)
            setattr(checkout,key,value)
            with self.assertRaises(PaymentsUnavailable):
                self.payments.webhook(raw,headers)
            setattr(checkout,key,previous)
        self.assertEqual(self.accounts.vin_credits(self.user),0)
        self.payments.webhook(raw,headers)
        self.assertEqual(self.accounts.vin_credits(self.user),1)

    def test_failure_expiry_late_success_and_fee_tracking(self):
        order = self.provider.begin(self.user, "tier1_weekly")
        ref = order["reference"]
        self.provider.notify(order, "collection.failed")
        self.assertEqual(self.payments.status(self.user,ref)["status"], "failed")
        self.provider.notify(order, "checkout.expired")
        self.provider.notify(order, "collection.failed")
        self.assertEqual(self.payments.status(self.user,ref)["status"], "expired")
        self.assertEqual(self.accounts.get(self.user).plan.code,"free")
        checkout = self.provider.complete(order)
        checkout.payment_status = "paid"
        checkout.charge.amount, checkout.charge.currency = "7650.00", "NGN"
        self.provider.notify(order, "collection.succeeded")
        self.provider.notify(order, "checkout.expired")
        self.provider.notify(order, "collection.failed")
        self.assertEqual(self.accounts.get(self.user).plan.code, "tier1_weekly")
        row, = Management(self.db).payments()
        self.assertEqual((row["status"],row["amount"],row["charged_currency"],row["fee_usd"]),
                         ("paid","5.00","NGN","0.65"))

    def test_uncertain_write_is_not_resubmitted_and_can_reconcile(self):
        def lost(**params):
            self.provider._create(**params)
            raise BachsTimeoutError("lost", outcome_unknown=True)
        self.provider.sessions.create.side_effect = lost
        quote = self.payments.quote(self.user, "vin_check")
        with self.assertRaises(PaymentsUnavailable):
            self.payments.checkout(self.user, quote["reference"])
        retry = self.payments.quote(self.user, "vin_check")
        self.assertEqual(retry["reference"],quote["reference"])
        self.assertEqual(self.payments.checkout(self.user, quote["reference"])["status"], "uncertain")
        self.provider.sessions.create.assert_called_once()
        self.provider.complete(quote)
        self.provider.notify(quote)
        self.assertEqual(self.accounts.vin_credits(self.user), 1)

    def test_recover_a_lost_read_without_resubmitting_the_write(self):
        order = self.payments.quote(self.user, "tier1_weekly")
        get = self.provider.sessions.get
        normal = get.side_effect
        get.side_effect = BachsTimeoutError("read expired", outcome_unknown=False)
        with self.assertRaises(PaymentsUnavailable):
            self.payments.checkout(self.user, order["reference"])
        existing = self.payments.quote(self.user, "tier1_weekly")
        self.assertEqual(existing["status"], "checking")
        self.assertNotIn("url", existing)
        get.side_effect = normal
        recovered = self.payments.checkout(self.user, order["reference"])
        self.assertEqual(recovered["status"], "pending")
        self.assertTrue(recovered["url"].startswith("https://sandbox-checkout.bachs.io/"))
        self.provider.sessions.create.assert_called_once()

    def test_checkout_does_not_use_a_price_quoted_before_a_plan_change(self):
        quote = self.payments.quote(self.user, "tier2_monthly")
        self.provider.pay(self.user, "tier1_monthly")
        stale = self.payments.checkout(self.user, quote["reference"])
        self.assertEqual(stale["status"], "expired")
        self.assertNotIn("url", stale)
        self.assertEqual(self.payments.quote(self.user,"tier2_monthly")["kind"],"upgrade")

    def test_local_checkout_has_no_redirect_and_invalid_url_cannot_reach_browser(self):
        local = Provider(self.accounts, origin="http://localhost:8000")
        def unsafe(**params):
            session = local._create(**params)
            session.checkout_url = "https://sandbox-checkout.bachs.io.other.example/c/test"
            return session
        local.sessions.create.side_effect = unsafe
        with self.assertRaises(PaymentsUnavailable):
            local.begin(self.user,"vin_check")
        self.assertNotIn("success_url", local.sessions.create.call_args.kwargs)
        self.assertNotIn("cancel_url", local.sessions.create.call_args.kwargs)
        self.assertNotIn("url", local.payments.quote(self.user,"vin_check"))

    def test_definitive_rejection_has_no_access_or_automatic_retry(self):
        self.provider.sessions.create.side_effect = BachsApiError(422,{})
        quote = self.payments.quote(self.user, "vin_check")
        with self.assertRaises(PaymentsUnavailable):
            self.payments.checkout(self.user, quote["reference"])
        self.assertEqual(self.payments.status(self.user, quote["reference"])["status"],"rejected")
        self.provider.sessions.create.assert_called_once()
        self.assertEqual(self.accounts.vin_credits(self.user), 0)

    def test_standalone_credit_follows_link_and_only_one_report_can_spend_it(self):
        self.provider.pay(self.user, "vin_check")
        self.accounts.get_or_create(42,42)
        self.accounts.mark_verified_email(42,"ada@example.com",channel="telegram")
        self.assertEqual(self.accounts.get(42).plan.code, "free")
        with ThreadPoolExecutor(6) as pool:
            requests = list(pool.map(lambda i:self.accounts.reserve_vin(self.user if i%2 else 42,str(i)),range(6)))
        self.assertEqual(sum(requests),1)
        winner = str(requests.index(True))
        self.accounts.finish_vin(winner, delivered=False)
        self.assertEqual(self.accounts.vin_credits(42),1)
        self.assertTrue(self.accounts.reserve_vin(42, "web"))
        self.store.deliver(self.user, 77, Delivery("Report", vin_reservation_id="web"))
        self.accounts.finish_vin("web", delivered=False)
        self.assertFalse(self.accounts.reserve_vin(self.user, "extra"))
        self.assertEqual(self.accounts.used_today(42),0)

    def test_grandfathered_benefits_are_spent_first(self):
        end = datetime.now(timezone.utc)+timedelta(days=2)
        seed_legacy(self.accounts,self.user,"tier1_weekly",end)
        self.provider.pay(self.user,"vin_check")
        for index in range(7):
            self.assertTrue(self.accounts.reserve_vin(self.user,str(index)))
        self.assertEqual(self.accounts.vin_credits(self.user),1)
        self.assertTrue(self.accounts.reserve_vin(self.user,"after",end+timedelta(days=90)))
        self.assertEqual(self.accounts.vin_credits(self.user),0)

    def test_fair_use_warning_pause_escalation_and_recovery(self):
        self.provider.pay(self.user, "tier3_monthly")
        self.provider.pay(self.user, "vin_check")
        self.accounts.get_or_create(42,42)
        self.accounts.mark_verified_email(42,"ada@example.com",channel="telegram")
        now = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=6)
        def normal_day(day):
            for i in range(30):
                ref = f"{day.date()}-daily-{i}"
                self.assertTrue(self.accounts.reserve_result(self.user,ref,day))
                self.assertEqual(self.accounts.check_fair_use(self.user,ref,day),(None,False))
                self.accounts.finish_result(ref,delivered=True)
        normal_day(now)
        for n,minutes in enumerate((15,30,60,15)):
            if n==3:
                now += timedelta(days=1)
                normal_day(now)
            for i in range(11):
                ref = f"incident-{n}-{i}"
                for _ in range(2):
                    self.assertEqual(self.accounts.check_fair_use(self.user if i%2 else 42,ref,now),(None,i==10))
            until = now + timedelta(minutes=minutes)
            self.assertEqual(self.accounts.check_fair_use(42,f"pause-{n}", now),(until,False))
            self.assertEqual(self.accounts.check_fair_use(self.user,"still",until-timedelta(seconds=1)),(until,False))
            now = until
        self.assertTrue(self.accounts.reserve_vin(42,"allowed"))

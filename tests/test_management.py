from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.accounts import Accounts
from car_finder.admin_web import AdminApplication
from car_finder.analytics import Analytics, RunUsage
from car_finder.database import Database
from car_finder.management import Management
from car_finder.plans import PLANS, plan_expiry
from car_finder.schedules import Schedules
from car_finder.service import ConversationService
from car_finder.storage import Inbox
from car_finder.telegram import TelegramError


def update(number, text, user_id=42):
    return {"update_id": number, "message": {"chat": {"id": user_id, "type": "private"},
                                              "from": {"id": user_id}, "text": text}}


def website_update(number, text, user_id=42):
    return {**update(number, text, user_id), "_channel": "website"}


class FakeAgent:
    model = "example"

    def __init__(self):
        self.calls = []

    async def run(self, *args, **kwargs):
        self.calls.append(args)
        raise AssertionError("This request should not call the agent")


class ManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "app.db"
        self.db = Database(self.path)
        self.accounts = Accounts(self.db)
        self.analytics = Analytics(self.db)
        self.management = Management(self.db)
        self.schedules = Schedules(self.db)
        for user, name in [(42, "Olu"), (43, "Ada")]:
            self.accounts.get_or_create(user, user)
            self.accounts.save_name(user, name)
            self.accounts.save_email(user, "customer@example.com")
        self.management.save_payment_configuration({"ngn_bank": "Example Bank\nName: Car Finder\nAccount: 123",
            "usd_bank": "USD Bank\nAccount: 456", "usd_tier2_monthly": "35.00"})
        self.agent = FakeAgent()
        self.service = ConversationService(self.agent, accounts=self.accounts, analytics=self.analytics,
                                           schedules=self.schedules, management=self.management)

    def tearDown(self):
        self.temp.cleanup()

    async def test_default_bank_flow_creates_reference_and_requires_admin_verification(self):
        self.assertEqual(self.management.payment_configuration()["payment_method"], "bank")
        _, plans = await self.service.respond(update(101, "/plans"))
        self.assertIn("₦250,000/month", plans)
        self.assertIn("Free: 1 search result per day and no VIN checks", plans)
        self.assertIn("Tier 2 monthly: 10 search results per day and 150 VIN checks per payment", plans)
        self.assertIn("₦75,000/month", plans)
        self.assertIn("₦750,000/month", plans)
        self.assertNotIn("Stars", plans)
        _, options = await self.service.respond(website_update(102, "/pay"))
        self.assertIn("/pay_tier2_monthly_ngn", options)
        self.assertIn("5 search results per day and 7 VIN checks per payment", options)
        self.assertIn("5 search results per day and 30 VIN checks per payment", options)
        self.assertIn("10 search results per day and 150 VIN checks per payment, plus daily scheduled searches", options)
        self.assertIn("Unlimited search results and unlimited VIN checks", options)
        _, response = await self.service.respond(website_update(103, "/pay_tier2_monthly_ngn"))
        payment = self.management.payments()[0]
        self.assertIn("Example Bank", response)
        self.assertIn("NGN 250000.00", response)
        self.assertIn(payment["reference"], response)
        _, retry = await self.service.respond(website_update(103, "/pay_tier2_monthly_ngn"))
        self.assertEqual(retry, response)
        await self.service.respond(update(104, f"/paid {payment['reference']} 250000"))
        self.assertEqual(self.accounts.get(42).plan.code, "free")
        self.management.review_payment(payment["reference"], "admin", approve=True)
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")

    async def test_switch_preserves_bank_requests_and_disables_new_wrong_method(self):
        bank_request = self.management.create_payment(42, "tier2_monthly", "NGN", "telegram:110")
        self.management.save_payment_configuration({"payment_method": "stars"})
        self.assertEqual(Management(self.db).payment_configuration()["payment_method"], "stars")
        self.assertIn("Example Bank", self.management.payment_configuration()["ngn_bank"])
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.management.create_payment(42, "tier2_monthly", "NGN", "wrong-method")
        _, plans = await self.service.respond(update(111, "/plans"))
        self.assertIn("10,000 Stars", plans)
        self.assertNotIn("₦250,000", plans)
        _, reported = await self.service.respond(update(112, f"/paid {bank_request['reference']} 250000"))
        self.assertIn("administrator will verify", reported)
        self.management.review_payment(bank_request["reference"], "admin", approve=True)
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")

    async def test_switching_off_stars_rejects_checkout_but_honors_confirmed_payment(self):
        self.management.save_payment_configuration({"payment_method": "stars"})
        self.service.stars.present_terms(42)
        self.service.stars.accept_terms(42)
        _, delivery = await self.service.respond(update(120, "/stars tier3_monthly"))
        query = {"from": {"id": 42}, "invoice_payload": delivery.invoice["payload"],
                 "currency": "XTR", "total_amount": 30000}
        self.assertTrue(self.service.stars.validate_checkout(query))
        self.management.save_payment_configuration({"payment_method": "bank"})
        self.assertFalse(self.service.stars.validate_checkout(query))
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.service.stars.create_invoice(42, "tier3_monthly", "stars-disabled")
        receipt = {"currency": "XTR", "total_amount": 30000,
                   "invoice_payload": delivery.invoice["payload"], "telegram_payment_charge_id": "paid-before-switch"}
        payment_update = {"update_id": 121, "message": {"chat": {"id": 42, "type": "private"},
                          "from": {"id": 42}, "successful_payment": receipt}}
        _, confirmation = await self.service.respond(payment_update)
        self.assertIn("Payment received", confirmation)
        self.assertEqual(self.accounts.get(42).plan.code, "tier3_monthly")
        _, options = await self.service.respond(website_update(122, "/pay"))
        self.assertIn("/pay_tier2_monthly_ngn", options)
        self.assertNotIn("Stars", options)

    def test_switch_preserves_bank_prices_and_rejects_invalid_method(self):
        self.management.save_payment_configuration({"payment_method": "stars"})
        config = self.management.payment_configuration()
        self.assertEqual(config["usd_tier2_monthly"], "35.00")
        self.assertEqual(config["usd_bank"], "USD Bank\nAccount: 456")
        with self.assertRaisesRegex(ValueError, "Choose bank"):
            self.management.save_payment_configuration({"payment_method": "invalid", "usd_bank": "should not save"})
        self.assertEqual(self.management.payment_configuration(), config)

    async def test_legacy_transfer_flow_is_scoped_idempotent_and_requires_review(self):
        payment = self.management.create_payment(42, "tier2_monthly", "NGN", "legacy-request")
        reference = payment["reference"]
        retry = self.management.create_payment(42, "tier2_monthly", "NGN", "legacy-request")
        self.assertEqual(retry, payment)
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE payment_requests SET expected_amount=? WHERE reference=?", ("50000.00", reference))
        self.assertEqual(len(self.management.payments()), 1)
        _, wrong_user = await self.service.respond(update(2, f"/paid {reference} 50000", user_id=43))
        self.assertIn("not found", wrong_user)
        _, reported = await self.service.respond(update(3, f"/paid {reference} 50000"))
        self.assertIn("administrator will verify", reported)
        self.assertEqual(self.accounts.get(42).plan.code, "free")
        self.assertEqual(self.management.dashboard()["reported_payments"], 1)
        result = self.management.review_payment(reference, "admin", approve=True)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")
        self.assertEqual(self.management.dashboard()["reported_payments"], 0)
        with self.assertRaises(ValueError):
            self.management.review_payment(reference, "admin", approve=True)
        self.assertEqual(self.agent.calls, [])

    async def test_legacy_usd_underpayment_is_not_activated(self):
        with self.assertRaisesRegex(ValueError, "not configured"):
            self.management.create_payment(42, "tier1_weekly", "USD", "legacy-4")
        payment = self.management.create_payment(42, "tier2_monthly", "USD", "legacy-5")
        self.assertEqual(payment["expected_amount"], "35.00")
        ref = payment["reference"]
        await self.service.respond(update(6, f"/paid {ref} 30"))
        with self.assertRaisesRegex(ValueError, "below the price"):
            self.management.review_payment(ref, "admin", approve=True)
        self.assertEqual(self.accounts.get(42).plan.code, "free")
        await self.service.respond(update(7, f"/paid {ref} 35"))
        self.management.review_payment(ref, "admin", approve=True)
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")

    async def test_bank_usd_prices_are_offered_in_the_bot(self):
        self.management.seed_usd_prices()
        _, plans = await self.service.respond(update(30, "/plans"))
        self.assertIn("Tier 2 monthly: $200.00", plans)
        self.assertNotIn("Stars", plans)
        _, payment = await self.service.respond(website_update(31, "/pay tier2_monthly USD"))
        self.assertIn("USD 200.00", payment)
        self.assertIn("USD Bank", payment)
        self.assertEqual(len(self.management.payments()), 1)

    async def test_each_bank_plan_quotes_requested_ngn_and_usd_prices(self):
        self.management.seed_usd_prices()
        expected = {
            "tier1_weekly": ("25000.00", "20.00"),
            "tier1_monthly": ("75000.00", "60.00"),
            "tier2_monthly": ("250000.00", "200.00"),
            "tier3_monthly": ("750000.00", "600.00"),
        }
        _, menu = await self.service.respond(website_update(190, "/pay"))
        for code, (_, usd) in expected.items():
            self.assertIn(f"/pay_{code}_usd — ${usd}", menu)
        self.assertIn("available listing photos", menu)
        for i, (plan, (ngn, usd)) in enumerate(expected.items()):
            for offset, (currency, expected_amount) in enumerate((("NGN", ngn), ("USD", usd))):
                _, answer = await self.service.respond(website_update(200 + 2*i + offset, f"/pay {plan} {currency}"))
                self.assertIn(f"{currency} {expected_amount}", answer)

    async def test_incoming_support_messages_bypass_car_filter_and_are_deduplicated(self):
        request = update(8, "/admin 'I need help with my payment'")
        _, response = await self.service.respond(request)
        await self.service.respond(request)
        self.assertIn("sent to the administrator", response)
        messages = self.management.messages(42)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["body"], "I need help with my payment")
        self.assertEqual(self.management.dashboard()["unread_messages"], 1)
        self.management.mark_messages_read(42)
        self.assertEqual(self.management.dashboard()["unread_messages"], 0)
        self.assertEqual(self.agent.calls, [])

    async def test_blocking_stops_bot_and_scheduled_searches_but_allows_support(self):
        now = datetime.now(timezone.utc)
        self.accounts.set_plan(42, "tier2_monthly", now + timedelta(days=5))
        inbox = Inbox(self.path)
        self.addCleanup(inbox.close)
        self.schedules.add(42, 42, "00:00", "Find a GLE", now=now - timedelta(days=1))
        self.accounts.set_blocked(42, True)
        _, response = await self.service.respond(update(9, "Find a GLE"))
        self.assertIn("blocked", response)
        self.assertEqual(self.schedules.enqueue_due(now), 0)
        _, response = await self.service.respond(update(10, "/admin Please unblock me"))
        self.assertIn("sent to the administrator", response)
        self.accounts.set_blocked(42, False)
        self.assertFalse(self.accounts.is_blocked(42))
        self.assertEqual(self.agent.calls, [])

    def test_admin_messages_record_real_delivery_success_and_failure(self):
        sent = []
        app = AdminApplication(self.db, "owner", "long-test-password", sender=lambda token, chat, text: sent.append((chat, text)))
        app.send_message(42, "The transfer is confirmed. Welcome!")
        self.assertEqual(sent, [(42, "The transfer is confirmed. Welcome!")])
        self.assertEqual(self.management.messages(42)[0]["status"], "sent")
        def failed(*_):
            raise TelegramError("sendMessage", 403)
        app.sender = failed
        with self.assertRaisesRegex(ValueError, "could not deliver"):
            app.send_message(42, "Hello again")
        self.assertEqual(self.management.messages(42)[0]["status"], "failed")
        self.assertEqual(self.management.messages(42)[0]["error_code"], "403")

    def test_usage_totals_and_per_user_are_correct(self):
        self.analytics.record(42, "one", "example", "results", RunUsage(100, 30, 0, 20, 2, Decimal("0.25")))
        self.analytics.record(43, "two", "example", "results", RunUsage(50, 0, 0, 10, 1, None))
        report = self.management.dashboard()
        self.assertEqual(report["totals"]["input_tokens"], 150)
        self.assertEqual(report["totals"]["output_tokens"], 30)
        self.assertEqual(report["totals"]["unpriced_runs"], 1)
        self.assertEqual(Decimal(report["totals"]["estimated_usd"]), Decimal("0.25"))
        user = next(row for row in report["users"] if row["user_id"] == 42)
        self.assertEqual((user["input_tokens"], user["output_tokens"]), (100, 20))

    def test_initial_bank_details_preserve_leading_zeroes_and_admin_edits(self):
        database = Database(Path(self.temp.name) / "fresh.db")
        management = Management(database)
        management.seed_bank_details("GTB account 0101234567", "GTB account 0111234567")
        self.assertEqual(management.payment_configuration()["ngn_bank"], "GTB account 0101234567")
        self.assertEqual(management.payment_configuration()["usd_bank"], "GTB account 0111234567")
        management.save_payment_configuration({"ngn_bank": "Updated by admin", "usd_bank": "USD account"})
        management.seed_bank_details("Original NGN", "Original USD")
        self.assertEqual(management.payment_configuration()["ngn_bank"], "Updated by admin")
        self.assertEqual(management.payment_configuration()["usd_bank"], "USD account")

    def test_usd_prices_follow_new_rate_and_preserve_later_admin_edits(self):
        database = Database(Path(self.temp.name) / "pricing.db")
        management = Management(database)
        with database.transaction(write=True) as q:
            q.execute("INSERT INTO payment_settings(setting_key, setting_value) VALUES (?, ?)", ("usd_ngn_rate_applied", "1250.00"))
            q.execute("INSERT INTO payment_settings(setting_key, setting_value) VALUES (?, ?)", ("usd_tier2_monthly", "40.00"))
        management.seed_usd_prices()
        config = management.payment_configuration()
        self.assertEqual([config[f"usd_{code}"] for code in
                          ("tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly")],
                         ["20.00", "60.00", "200.00", "600.00"])
        config["usd_tier2_monthly"] = "45"
        management.save_payment_configuration(config)
        management.seed_usd_prices("1250.00")
        self.assertEqual(management.payment_configuration()["usd_tier2_monthly"], "45.00")
        management.seed_usd_prices("1000")
        self.assertEqual(management.payment_configuration()["usd_tier2_monthly"], "250.00")

    def test_new_usd_schedule_is_applied_once_then_preserves_admin_edits(self):
        database = Database(Path(self.temp.name) / "updated-pricing.db")
        management = Management(database)
        with database.transaction(write=True) as q:
            for key, value in {
                "usd_ngn_rate_applied": "1250.00:0,25000,50000,250000,500000",
                "usd_tier1_weekly": "22.00", "usd_tier1_monthly": "40.00",
                "usd_tier2_monthly": "210.00", "usd_tier3_monthly": "400.00",
            }.items():
                q.execute("INSERT INTO payment_settings(setting_key, setting_value) VALUES (?, ?)", (key, value))
        management.seed_usd_prices()
        config = management.payment_configuration()
        self.assertEqual([config[f"usd_{code}"] for code in
                          ("tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly")],
                         ["20.00", "60.00", "200.00", "600.00"])
        management.save_payment_configuration({"usd_tier3_monthly": "610"})
        management.seed_usd_prices()
        self.assertEqual(management.payment_configuration()["usd_tier3_monthly"], "610.00")

    def test_price_update_preserves_existing_payment_quote(self):
        old = self.management.create_payment(42, "tier2_monthly", "USD", "old-quote")
        self.assertEqual(old["expected_amount"], "35.00")
        self.management.seed_usd_prices()
        new = self.management.create_payment(42, "tier2_monthly", "USD", "new-quote")
        self.assertEqual(new["expected_amount"], "200.00")
        previous = next(row for row in self.management.payments() if row["reference"] == old["reference"])
        self.assertEqual(previous["expected_amount"], "35.00")

    def test_concurrent_verification_grants_once(self):
        payment = self.management.create_payment(42, "tier2_monthly", "NGN", "unique")
        self.management.report_payment(42, payment["reference"], "250000")
        def verify(_):
            try:
                self.management.review_payment(payment["reference"], "admin", approve=True)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(verify, range(4)))
        self.assertEqual(sum(results), 1)
        with self.db.transaction() as q:
            count = q.execute("SELECT COUNT(*) AS total FROM subscription_changes WHERE user_id=?", (42,)).fetchone()["total"]
        self.assertEqual(count, 1)

    def test_verified_renewal_extends_the_unexpired_plan(self):
        original_expiry = datetime.now(timezone.utc) + timedelta(days=12)
        self.accounts.set_plan(42, "tier2_monthly", original_expiry)
        self.assertTrue(self.accounts.reserve_vin(42, "vin-before-renewal"))
        self.accounts.finish_vin("vin-before-renewal", delivered=True)
        payment = self.management.create_payment(42, "tier2_monthly", "NGN", "renewal")
        self.management.report_payment(42, payment["reference"], "250000")
        self.assertEqual(self.accounts.vin_used_in_allowance(42), 1)
        self.management.review_payment(payment["reference"], "admin", approve=True)
        self.assertEqual(self.accounts.get(42).plan_expires_at, plan_expiry(PLANS["tier2_monthly"], original_expiry))
        self.assertEqual(self.accounts.vin_used_in_allowance(42), 1)
        for i in range(149):
            self.assertTrue(self.accounts.reserve_vin(42, f"before-boundary-{i}"))
        self.assertFalse(self.accounts.reserve_vin(42, "old-allowance-full"))
        self.assertEqual(self.accounts.vin_used_in_allowance(42, original_expiry), 0)
        for i in range(150):
            self.assertTrue(self.accounts.reserve_vin(42, f"after-boundary-{i}", original_expiry))
        self.assertFalse(self.accounts.reserve_vin(42, "no-extra-rollover", original_expiry))

    def test_rejected_renewal_does_not_reset_vin_allowance(self):
        self.accounts.set_plan(42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=5))
        self.assertTrue(self.accounts.reserve_vin(42, "vin-before-rejection"))
        self.accounts.finish_vin("vin-before-rejection", delivered=True)
        payment = self.management.create_payment(42, "tier1_weekly", "NGN", "rejected-renewal")
        self.management.report_payment(42, payment["reference"], "25000")
        self.management.review_payment(payment["reference"], "admin", approve=False)
        self.assertEqual(self.accounts.vin_used_in_allowance(42), 1)


if __name__ == "__main__":
    unittest.main()

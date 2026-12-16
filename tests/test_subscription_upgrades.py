from payment_fixtures import Provider, seed_legacy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from car_finder.accounts import Accounts
from car_finder.agent import ScheduleInterpretation, ScheduleReply
from car_finder.analytics import Analytics, RunUsage
from car_finder.database import Database
from car_finder.management import Management
from car_finder.plans import PLANS, plan_expiry
from car_finder.schedules import Schedules
from car_finder.service import ConversationService
from car_finder.subscription_upgrades import create_upgrade_quote, utc, quote_details
from car_finder.storage import Inbox
from car_finder.website_store import WebsiteStore


def update(number, text):
    return {"update_id": number, "message": {"chat": {"id": 42, "type": "private"},
                                              "from": {"id": 42}, "text": text}}


class ScheduleAgent:
    model = "test"

    async def interpret_schedule(self, chat_id, user_id, text):
        return ScheduleReply(ScheduleInterpretation(action="create", message="", frequency="daily",
            local_time="07:00", timezone_name=None, criteria="2021 Mercedes S500 in Lagos"), RunUsage())


class UpgradeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "app.db")
        self.accounts = Accounts(self.db)
        self.analytics = Analytics(self.db)
        self.management = Management(self.db)
        self.schedules = Schedules(self.db)
        self.provider = Provider(self.accounts)
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "customer@example.com")
        self.service = ConversationService(ScheduleAgent(), accounts=self.accounts, analytics=self.analytics,
                                           schedules=self.schedules, management=self.management)

    def tearDown(self):
        self.temp.cleanup()

    def seed_monthly_periods(self, count=3):
        start = datetime.now(timezone.utc) - timedelta(days=7)
        end = plan_expiry(PLANS["tier1_monthly"], start)
        seed_legacy(self.accounts, 42, "tier1_monthly", end)
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE customers SET created_at=? WHERE user_id=?", ((start - timedelta(days=1)).isoformat(), 42))
            q.execute("UPDATE subscription_changes SET recorded_at=? WHERE user_id=?", (start.isoformat(), 42))
            q.execute("UPDATE subscription_period_starts SET starts_at=?", (start.isoformat(),))
        boundaries = [end]
        for _ in range(count - 1):
            end = plan_expiry(PLANS["tier1_monthly"], end)
            seed_legacy(self.accounts, 42, "tier1_monthly", end)
            boundaries.append(end)
        return start, boundaries

    def upgrade(self):
        order = self.provider.begin(42, "tier2_monthly")
        with self.db.transaction() as q:
            return order, quote_details(q, order["reference"])

    def test_prepaid_periods_retain_existing_vin_usage_through_successive_upgrades(self):
        self.seed_monthly_periods(3)
        self.assertTrue(self.accounts.reserve_vin(42, "earlier"))
        self.accounts.finish_vin("earlier", delivered=True)
        order, quote = self.upgrade()
        self.assertEqual(len(quote["periods"]), 3)
        self.assertTrue(self.accounts.reserve_vin(42, "during"))
        self.accounts.finish_vin("during", delivered=True)
        self.provider.complete(order)
        self.provider.notify(order)
        self.provider.pay(42, "tier3_monthly")
        self.assertEqual(self.accounts.get(42).plan.code, "tier3_monthly")
        self.assertEqual(self.accounts.get(42).plan.vin_checks_per_payment, 30)
        self.assertEqual(self.accounts.vin_used_in_allowance(42), 2)
        self.assertEqual([period["plan_code"] for period in self.accounts.upcoming_periods(42)], ["tier3_monthly"] * 2)
        self.assertEqual(self.accounts.vin_allowance_status(42, self.accounts.upcoming_periods(42)[0]["starts_at"])[0], 0)

    def test_webhook_after_expiry_preserves_prepaid_time_if_paid_on_time(self):
        _, ends = self.seed_monthly_periods(2)
        order, quote = self.upgrade()
        self.provider.complete(order)
        later = ends[0] + timedelta(days=1)
        with patch("car_finder.payments._now", return_value=later):
            self.provider.notify(order)
        expected = ends[-1] + (later - utc(quote["quoted_at"]))
        self.assertEqual(utc(self.provider.payments.status(42, order["reference"])["ends_at"]), expected)
        self.assertEqual(self.accounts.get(42, later).plan.code, "tier2_monthly")
        self.assertEqual(self.accounts.get(42, expected).plan.code, "free")

    def test_stale_paid_upgrade_is_flagged_without_replacing_newer_access(self):
        self.seed_monthly_periods(2)
        order, _ = self.upgrade()
        self.accounts.set_plan(42, "tier3_monthly", None, extend_by_plan=True)
        self.provider.complete(order)
        self.provider.notify(order)
        self.assertEqual(self.provider.payments.status(42,order["reference"])["status"], "review")
        self.assertEqual(self.accounts.get(42).plan.code, "tier1_monthly")
        self.assertEqual(self.accounts.upcoming_periods(42)[-1]["plan_code"], "tier3_monthly")
        self.assertEqual(self.management.dashboard()["reported_payments"], 1)

    def test_unexpected_error_during_upgrade_rolls_back_for_redelivery(self):
        self.seed_monthly_periods(2)
        order, _ = self.upgrade()
        self.provider.complete(order)
        event = self.provider.signed(order)
        with patch("car_finder.subscription_upgrades.uuid.uuid4", side_effect=["first", ValueError("failure")]):
            with self.assertRaisesRegex(ValueError, "failure"):
                self.provider.payments.webhook(*event)
        with self.db.transaction() as q:
            self.assertEqual(q.execute("SELECT COUNT(*) FROM subscription_segments").fetchone()[0], 0)
            self.assertEqual(q.execute("SELECT COUNT(*) FROM bachs_events").fetchone()[0], 0)
        self.provider.payments.webhook(*event)
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")
        self.assertEqual(len(self.accounts.upcoming_periods(42)), 1)

    def test_higher_prepaid_tier_in_a_sequence_is_preserved(self):
        self.seed_monthly_periods(1)
        self.provider.pay(42, "tier1_weekly")
        self.accounts.set_plan(42, "tier3_monthly", None, extend_by_plan=True)
        self.accounts.set_plan(42, "tier1_monthly", None, extend_by_plan=True)
        order, quote = self.upgrade()
        self.assertEqual([period["from_plan"] for period in quote["periods"]],
                         ["tier1_monthly", "tier1_weekly", "tier1_monthly"])
        self.provider.complete(order)
        self.provider.notify(order)
        self.assertEqual([p["plan_code"] for p in self.accounts.upcoming_periods(42)],
                         ["tier2_monthly", "tier3_monthly", "tier2_monthly"])

    def test_exact_example_and_weekly_calculation(self):
        start = datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        seed_legacy(self.accounts, 42, "tier1_monthly", end)
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE customers SET created_at=? WHERE user_id=?", (start.isoformat(), 42))
            q.execute("UPDATE subscription_changes SET recorded_at=? WHERE user_id=?", (start.isoformat(), 42))
            q.execute("UPDATE subscription_period_starts SET starts_at=?", (start.isoformat(),))
            customer = q.execute("SELECT * FROM customers WHERE user_id=?", (42,)).fetchone()
            prices = {code: plan.price_usd for code, plan in PLANS.items() if code != "free"}
            quote = create_upgrade_quote(q, self.accounts, 42, customer, "tier2_monthly", "USD",
                                         prices, "fixed-month", start + timedelta(days=7))
            self.assertEqual(quote["amount"], "11.50")
            self.assertEqual(quote["vin_limit"], 30)
        weekly_end = start + timedelta(days=7)
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM subscription_changes")
            q.execute("DELETE FROM subscription_period_starts")
            q.execute("UPDATE customers SET plan_code='tier1_weekly',plan_expires_at=? WHERE user_id=?", (weekly_end.isoformat(), 42))
            q.execute("INSERT INTO subscription_changes VALUES (?, ?, ?, ?, ?, ?)",
                      ("weekly", 42, "tier1_weekly", weekly_end.isoformat(), start.isoformat(), "admin"))
            q.execute("INSERT INTO subscription_period_starts VALUES (?, ?)", ("weekly", start.isoformat()))
            customer = q.execute("SELECT * FROM customers WHERE user_id=?", (42,)).fetchone()
            quote = create_upgrade_quote(q, self.accounts, 42, customer, "tier2_monthly", "USD",
                                         prices, "fixed-week", start + timedelta(days=4))
            self.assertEqual(quote["amount"], "0.86")
            self.assertEqual(quote["vin_limit"], 7)

    def test_imported_subscription_with_only_final_expiry_includes_future_periods(self):
        _, ends = self.seed_monthly_periods(3)
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM subscription_period_starts")
            q.execute("DELETE FROM subscription_changes")
        order, quote = self.upgrade()
        periods = quote["periods"]
        self.assertEqual(len(periods), 3)
        self.assertEqual(utc(periods[-1]["ends_at"]), ends[-1])
        self.provider.complete(order)
        self.provider.notify(order)
        self.assertEqual(self.accounts.get(42, utc(periods[1]["starts_at"])).plan.code, "tier2_monthly")

    def test_partial_legacy_history_does_not_merge_prepaid_months(self):
        _, ends = self.seed_monthly_periods(3)
        with self.db.transaction(write=True) as q:
            keep = q.execute("SELECT change_id FROM subscription_changes WHERE user_id=? AND expires_at=?",
                             (42, ends[-1].isoformat())).fetchone()["change_id"]
            q.execute("DELETE FROM subscription_period_starts WHERE change_id<>?", (keep,))
            q.execute("DELETE FROM subscription_changes WHERE change_id<>?", (keep,))
        order, quote = self.upgrade()
        periods = quote["periods"]
        self.assertEqual(len(periods), 3)
        self.assertEqual(utc(periods[-1]["ends_at"]), ends[-1])

    def test_linked_channels_share_upgrade_and_scheduler_sees_it(self):
        self.seed_monthly_periods(2)
        self.accounts.mark_verified_email(42, "customer@example.com", channel="telegram")
        store = WebsiteStore(self.db)
        _, website_id = store.sign_in_verified("customer@example.com", "Olu")
        self.accounts.mark_verified_email(website_id, "customer@example.com", channel="website")
        self.provider.pay(website_id, "tier2_monthly")
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")
        self.assertEqual(self.accounts.get(website_id).plan.code, "tier2_monthly")
        self.accounts.reserve_vin(website_id, "linked-vin")
        self.assertEqual(self.accounts.vin_used_in_allowance(42), 1)
        now = datetime.now(timezone.utc)
        self.schedules.add(42, 42, "00:00", "Find a Mercedes S500 in Lagos", now=now - timedelta(days=1))
        inbox = Inbox(Path(self.db.target))
        try:
            self.assertEqual(self.schedules.enqueue_due(now), 1)
        finally:
            inbox.close()

    def test_linking_after_a_website_upgrade_keeps_future_periods_and_usage(self):
        store = WebsiteStore(self.db)
        _, website_id = store.sign_in_verified("new@example.com", "New customer")
        self.accounts.mark_verified_email(website_id, "new@example.com", channel="website")
        expiry = datetime.now(timezone.utc) + timedelta(days=20)
        seed_legacy(self.accounts, website_id, "tier1_monthly", expiry)
        next_expiry = plan_expiry(PLANS["tier1_monthly"], expiry)
        seed_legacy(self.accounts, website_id, "tier1_monthly", next_expiry)
        self.provider.pay(website_id, "tier2_monthly")
        self.accounts.reserve_vin(website_id, "website-vin")
        self.accounts.get_or_create(43, 43)
        self.accounts.save_name(43, "New customer")
        self.accounts.save_email(43, "new@example.com")
        self.accounts.mark_verified_email(43, "new@example.com", channel="telegram")
        self.assertEqual(self.accounts.linked_account(website_id), 43)
        self.assertEqual(self.accounts.get(43).plan.code, "tier2_monthly")
        self.assertEqual(self.accounts.vin_used_in_allowance(43), 1)
        self.assertEqual(self.accounts.get(43, expiry).plan.code, "tier2_monthly")

    def test_renewal_and_downgrade_queue_after_all_upgraded_periods(self):
        self.seed_monthly_periods(2)
        upgrade = self.provider.pay(42, "tier2_monthly")
        renewal = self.provider.pay(42, "tier2_monthly")
        self.assertEqual(renewal["starts_at"], upgrade["ends_at"])
        downgrade = self.provider.pay(42, "tier1_weekly")
        self.assertEqual(downgrade["starts_at"], renewal["ends_at"])
        self.assertEqual(self.accounts.get(42, utc(renewal["starts_at"])).plan.code, "tier2_monthly")
        self.assertEqual(self.accounts.get(42, utc(downgrade["starts_at"])).plan.code, "tier1_weekly")
        self.assertFalse(self.accounts.reserve_vin(42, "new-period", utc(renewal["starts_at"])))

    def test_admin_can_grant_a_future_period_or_revoke_upgraded_access(self):
        self.seed_monthly_periods(2)
        upgrade_review = self.provider.pay(42, "tier2_monthly")
        grant = self.accounts.set_plan(42, "tier3_monthly", None, source="web admin", extend_by_plan=True)
        self.assertEqual(grant["kind"], "queued")
        self.assertEqual(grant["starts_at"], upgrade_review["ends_at"])
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")
        self.assertEqual(self.accounts.get(42, utc(grant["starts_at"])).plan.code, "tier3_monthly")
        self.accounts.set_plan(42, "free", None, source="web admin", extend_by_plan=True)
        self.assertEqual(self.accounts.get(42).plan.code, "free")
        self.assertEqual(self.accounts.get(42, utc(grant["starts_at"])).plan.code, "free")
        with self.db.transaction() as q:
            self.assertEqual(q.execute("SELECT COUNT(*) AS total FROM subscription_segments").fetchone()["total"], 3)
            self.assertEqual(q.execute("SELECT COUNT(*) AS total FROM subscription_segment_revocations").fetchone()["total"], 3)

    async def test_saved_schedule_can_be_resumed_after_upgrade(self):
        self.seed_monthly_periods(1)
        request = "Schedule a 2021 Mercedes S500 in Lagos every morning at 7am"
        _, response = await self.service.respond(update(1, request))
        self.assertIn("/resume_schedule", response)
        self.assertEqual(self.schedules.upgrade_request(42)["request_text"], request)
        self.provider.pay(42, "tier2_monthly")
        _, response = await self.service.respond(update(2, "/resume_schedule"))
        self.assertIn("07:00", response)
        self.assertEqual(len(self.schedules.list_for_user(42)), 1)
        self.assertIsNone(self.schedules.upgrade_request(42))


if __name__ == "__main__":
    unittest.main()

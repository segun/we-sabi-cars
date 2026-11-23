from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from car_finder.accounts import Accounts
from car_finder.analytics import Analytics, usage_for_responses
from car_finder.database import Database
from car_finder.plans import PLANS, plan_expiry
from car_finder.schedules import Schedules
from car_finder.storage import Inbox
from car_finder.topics import is_car_related


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.database = Database(Path(self.tmp.name) / "test.db")
        self.accounts = Accounts(self.database)
        self.accounts.get_or_create(123, 123)
        self.accounts.save_name(123, "Olusegun Akintayo")
        self.accounts.save_email(123, "olu@example.com")

    def tearDown(self):
        self.tmp.cleanup()

    def test_free_results_are_reserved_atomically_and_reset_at_lagos_midnight(self):
        now = datetime(2026, 11, 19, 22, 30, tzinfo=timezone.utc)
        self.assertTrue(self.accounts.reserve_result(123, "first", now))
        self.accounts.finish_result("first", delivered=True)
        self.assertFalse(self.accounts.reserve_result(123, "second", now))
        self.assertTrue(self.accounts.reserve_result(123, "next-day", now + timedelta(hours=1)))

    def test_no_result_releases_a_free_slot_and_paid_plan_expires(self):
        now = datetime.now(timezone.utc)
        self.assertTrue(self.accounts.reserve_result(123, "empty", now))
        self.accounts.finish_result("empty", delivered=False)
        self.assertEqual(self.accounts.used_today(123, now), 0)
        self.accounts.set_plan(123, "tier2_monthly", now + timedelta(days=30))
        self.assertTrue(self.accounts.get(123).plan.scheduled_searches)
        self.accounts.set_plan(123, "tier3_monthly", now - timedelta(seconds=1))
        self.assertEqual(self.accounts.get(123).plan.code, "free")

    def test_concurrent_free_requests_cannot_exceed_one_reserved_slot(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            allowed = list(pool.map(lambda i: self.accounts.reserve_result(123, f"race-{i}"), range(12)))
        self.assertEqual(sum(allowed), 1)

    def test_price_and_capabilities_are_correct(self):
        self.assertEqual([PLANS[c].price_ngn for c in ("tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly")],
                         [25_000, 75_000, 250_000, 750_000])
        self.assertEqual([PLANS[c].price_stars for c in ("tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly")],
                         [1_000, 3_000, 10_000, 30_000])
        self.assertEqual([PLANS[c].price_usd for c in ("tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly")],
                         [Decimal("20"), Decimal("60"), Decimal("200"), Decimal("600")])
        self.assertTrue(PLANS["tier3_monthly"].listing_photos)
        self.assertTrue(all(plan.listings_per_result == 5 for plan in PLANS.values()))
        january = datetime(2027, 1, 31, 10, 0, tzinfo=timezone.utc)
        self.assertEqual(plan_expiry(PLANS["tier2_monthly"], january).day, 28)

    def test_search_and_vin_limits_for_each_plan(self):
        plans = (("free", 1, 0), ("tier1_weekly", 5, 7), ("tier1_monthly", 5, 30),
                 ("tier2_monthly", 10, 150), ("tier3_monthly", None, None))
        for index, (code, search_limit, vin_limit) in enumerate(plans):
            user = 200 + index
            self.accounts.get_or_create(user, user)
            if code != "free":
                self.accounts.set_plan(user, code, datetime.now(timezone.utc) + timedelta(days=1))
            with self.subTest(plan=code):
                for i in range((search_limit or 25) + 1):
                    allowed = self.accounts.reserve_result(user, f"search-{user}-{i}")
                    self.assertEqual(allowed, search_limit is None or i < search_limit)
                for i in range((vin_limit or 7) + 1):
                    allowed = self.accounts.reserve_vin(user, f"vin-{user}-{i}")
                    self.assertEqual(allowed, vin_limit is None or i < vin_limit)

    def test_vin_reservation_is_atomic_and_does_not_reset_at_midnight(self):
        self.accounts.set_plan(123, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=7))
        now = datetime.now(timezone.utc)
        next_day = (now.astimezone(self.accounts.timezone).replace(hour=0, minute=0, second=0, microsecond=0)
                    + timedelta(days=1)).astimezone(timezone.utc)
        with ThreadPoolExecutor(max_workers=8) as pool:
            allowed = list(pool.map(lambda i: self.accounts.reserve_vin(123, f"race-vin-{i}", now), range(12)))
        self.assertEqual(sum(allowed), 7)
        self.assertFalse(self.accounts.reserve_vin(123, "tomorrow-vin", next_day))
        self.assertEqual(self.accounts.vin_used_in_allowance(123, next_day), 7)

    def test_early_renewal_preserves_current_allowance_and_resets_at_the_boundary(self):
        expiry = datetime.now(timezone.utc) + timedelta(days=7)
        self.accounts.set_plan(123, "tier1_weekly", expiry)
        for i in range(3):
            self.assertTrue(self.accounts.reserve_vin(123, f"old-vin-{i}"))
            self.accounts.finish_vin(f"old-vin-{i}", delivered=True)
        self.accounts.set_plan(123, "tier1_weekly", expiry + timedelta(days=7))
        self.assertEqual(self.accounts.vin_used_in_allowance(123), 3)
        for i in range(4):
            self.assertTrue(self.accounts.reserve_vin(123, f"rest-of-old-{i}"))
        self.assertFalse(self.accounts.reserve_vin(123, "old-period-full"))
        self.assertEqual(self.accounts.vin_allowance_status(123, expiry), (0, expiry + timedelta(days=7)))
        for i in range(7):
            self.assertTrue(self.accounts.reserve_vin(123, f"new-vin-{i}", expiry))
        self.assertFalse(self.accounts.reserve_vin(123, "no-rollover", expiry))
        self.accounts.finish_vin("new-vin-0", delivered=False)
        self.assertTrue(self.accounts.reserve_vin(123, "released", expiry))

    def test_multiple_early_monthly_renewals_follow_the_actual_calendar_boundaries(self):
        first_end = datetime(2027, 1, 31, 10, 0, tzinfo=timezone.utc)
        second_end = plan_expiry(PLANS["tier1_monthly"], first_end)
        third_end = plan_expiry(PLANS["tier1_monthly"], second_end)
        self.accounts.set_plan(123, "tier1_monthly", first_end)
        before = first_end - timedelta(days=1)
        for number in range(2):
            self.assertTrue(self.accounts.reserve_vin(123, f"first-{number}", before))
        self.accounts.set_plan(123, "tier1_monthly", second_end)
        self.accounts.set_plan(123, "tier1_monthly", third_end)
        self.assertEqual(self.accounts.vin_allowance_status(123, before), (2, first_end))
        self.assertEqual(self.accounts.vin_allowance_status(123, first_end), (0, second_end))
        self.assertTrue(self.accounts.reserve_vin(123, "second", first_end))
        self.assertEqual(self.accounts.vin_allowance_status(123, second_end - timedelta(microseconds=1)), (1, second_end))
        self.assertEqual(self.accounts.vin_allowance_status(123, second_end), (0, third_end))
        self.assertEqual(self.accounts.get(123).plan_expires_at, third_end)

    def test_unused_checks_expire_when_renewed_period_begins(self):
        expiry = datetime.now(timezone.utc) + timedelta(days=5)
        self.accounts.set_plan(123, "tier1_weekly", expiry)
        for number in range(3):
            self.assertTrue(self.accounts.reserve_vin(123, f"unused-old-{number}"))
        self.accounts.set_plan(123, "tier1_weekly", expiry + timedelta(days=7))
        self.assertEqual(self.accounts.vin_used_in_allowance(123), 3)
        for number in range(7):
            self.assertTrue(self.accounts.reserve_vin(123, f"fresh-{number}", expiry))
        self.assertFalse(self.accounts.reserve_vin(123, "unused-checks-did-not-roll-over", expiry))

    def test_vin_period_boundary_counts_checks_with_and_without_fractional_seconds(self):
        expiry = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)
        self.accounts.set_plan(123, "tier1_weekly", expiry)
        self.accounts.set_plan(123, "tier1_weekly", expiry + timedelta(days=7))
        for number in range(7):
            instant = expiry + timedelta(microseconds=number)
            self.assertTrue(self.accounts.reserve_vin(123, f"boundary-{number}", instant))
        instant = expiry + timedelta(microseconds=7)
        self.assertEqual(self.accounts.vin_used_in_allowance(123, instant), 7)
        self.assertFalse(self.accounts.reserve_vin(123, "boundary-exhausted", instant))

    def test_concurrent_admin_renewals_preserve_every_paid_period(self):
        expiry = datetime.now(timezone.utc) + timedelta(days=5)
        self.accounts.set_plan(123, "tier1_monthly", expiry)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: self.accounts.set_plan(123, "tier1_monthly", None, extend_by_plan=True), range(2)))
        second_end = plan_expiry(PLANS["tier1_monthly"], expiry)
        third_end = plan_expiry(PLANS["tier1_monthly"], second_end)
        self.assertEqual(self.accounts.get(123).plan_expires_at, third_end)
        self.assertEqual(self.accounts.vin_allowance_status(123)[1], expiry)
        self.assertEqual(self.accounts.vin_allowance_status(123, expiry)[1], second_end)
        self.assertEqual(self.accounts.vin_allowance_status(123, second_end)[1], third_end)

    def test_switching_plans_resets_vin_allowance(self):
        expiry = datetime.now(timezone.utc) + timedelta(days=6)
        self.accounts.set_plan(123, "tier1_weekly", expiry)
        self.assertTrue(self.accounts.reserve_vin(123, "weekly-vin"))
        self.accounts.set_plan(123, "tier1_weekly", expiry + timedelta(days=7))
        self.accounts.set_plan(123, "tier1_monthly", expiry + timedelta(days=24))
        self.assertEqual(self.accounts.vin_used_in_allowance(123), 0)
        for i in range(30):
            self.assertTrue(self.accounts.reserve_vin(123, f"monthly-vin-{i}"))
        self.assertFalse(self.accounts.reserve_vin(123, "monthly-full"))

    def test_existing_plan_without_payment_history_counts_usage_in_inferred_period(self):
        expiry = datetime.now(timezone.utc) + timedelta(days=2)
        self.accounts.set_plan(123, "tier1_weekly", expiry)
        with self.database.transaction(write=True) as q:
            q.execute("DELETE FROM subscription_changes WHERE user_id=?", (123,))
        self.assertTrue(self.accounts.reserve_vin(123, "legacy-vin"))
        self.accounts.finish_vin("legacy-vin", delivered=True)
        self.assertEqual(self.accounts.vin_used_in_allowance(123), 1)
        self.accounts.set_plan(123, "tier1_weekly", expiry + timedelta(days=7))
        self.assertEqual(self.accounts.vin_allowance_status(123), (1, expiry))
        self.assertEqual(self.accounts.vin_allowance_status(123, expiry), (0, expiry + timedelta(days=7)))

    def test_legacy_renewal_history_without_starts_retains_period_boundaries(self):
        expiry = datetime.now(timezone.utc) + timedelta(days=2)
        self.accounts.set_plan(123, "tier1_weekly", expiry)
        self.assertTrue(self.accounts.reserve_vin(123, "legacy-used"))
        self.accounts.set_plan(123, "tier1_weekly", expiry + timedelta(days=7))
        self.accounts.set_plan(123, "tier1_weekly", expiry + timedelta(days=14))
        with self.database.transaction(write=True) as q:
            q.execute("DELETE FROM subscription_period_starts")
        self.assertEqual(self.accounts.vin_allowance_status(123), (1, expiry))
        self.assertEqual(self.accounts.vin_allowance_status(123, expiry), (0, expiry + timedelta(days=7)))
        self.assertEqual(self.accounts.vin_allowance_status(123, expiry + timedelta(days=7)), (0, expiry + timedelta(days=14)))

    def test_unlimited_plan_usage_is_still_counted_after_downgrade(self):
        self.accounts.set_plan(123, "tier3_monthly", datetime.now(timezone.utc) + timedelta(days=1))
        for number in range(2):
            self.assertTrue(self.accounts.reserve_result(123, f"tier3-result-{number}"))
            self.accounts.finish_result(f"tier3-result-{number}", delivered=True)
            self.assertTrue(self.accounts.reserve_vin(123, f"tier3-vin-{number}"))
            self.accounts.finish_vin(f"tier3-vin-{number}", delivered=True)
        self.accounts.set_plan(123, "free", None)
        self.assertFalse(self.accounts.reserve_result(123, "after-downgrade-search"))
        self.assertFalse(self.accounts.reserve_vin(123, "after-downgrade-vin"))

    def test_usage_cost_and_summary(self):
        usage = SimpleNamespace(input_tokens=10_000, output_tokens=1_500,
                                input_tokens_details=SimpleNamespace(cached_tokens=0, cache_write_tokens=0))
        search = SimpleNamespace(type="web_search_call", action=SimpleNamespace(type="search"))
        measured = usage_for_responses("gpt-6.2-astra", [SimpleNamespace(usage=usage, output=[search] * 3)])
        self.assertEqual(measured.estimated_usd, Decimal("0.17"))
        stats = Analytics(self.database)
        stats.record(123, "test-1", "gpt-6.2-astra", "results", measured)
        report = stats.report()
        self.assertEqual(report["estimated_usd"], Decimal("0.17"))
        self.assertEqual(report["web_search_calls"], 3)
        self.assertEqual(report["result_sets"], 1)

    def test_unknown_model_cost_is_not_reported_as_zero(self):
        usage = SimpleNamespace(input_tokens=1000, output_tokens=100,
                                input_tokens_details=SimpleNamespace(cached_tokens=0, cache_write_tokens=0))
        result = usage_for_responses("custom-model", [SimpleNamespace(usage=usage, output=[])])
        self.assertIsNone(result.estimated_usd)

    def test_scheduled_search_is_queued_once_and_stops_on_expiry(self):
        inbox = Inbox(Path(self.tmp.name) / "test.db")
        self.addCleanup(inbox.close)
        now = datetime(2026, 11, 19, 8, 0, tzinfo=timezone.utc)
        self.accounts.set_plan(123, "tier2_monthly", now + timedelta(days=1))
        schedules = Schedules(self.database)
        schedule_id = schedules.add(123, 123, "08:30", "Find a Toyota Camry in Lagos", now=now - timedelta(days=1))
        self.assertEqual(schedules.enqueue_due(now), 1)  # 09:00 Lagos
        self.assertEqual(schedules.enqueue_due(now), 0)
        job = inbox.claim()
        self.assertEqual(job.payload["_scheduled"]["schedule_id"], schedule_id)
        self.assertEqual(schedules.enqueue_due(now + timedelta(days=2)), 0)
        self.assertTrue(schedules.remove(123, schedule_id))

    def test_daily_search_uses_its_selected_time_zone(self):
        inbox = Inbox(Path(self.tmp.name) / "test.db")
        self.addCleanup(inbox.close)
        due = datetime(2026, 11, 19, 7, 0, tzinfo=timezone.utc)
        self.accounts.set_plan(123, "tier2_monthly", due + timedelta(days=1))
        schedules = Schedules(self.database)
        schedule_id = schedules.add(123, 123, "07:00", "Find a Toyota Camry in Lagos",
                                    timezone_name="Europe/London", now=due - timedelta(days=1))
        self.assertEqual(schedules.enqueue_due(due - timedelta(minutes=1)), 0)
        self.assertEqual(schedules.enqueue_due(due), 1)  # 07:00 in London, 08:00 in Lagos.
        self.assertEqual(inbox.claim().payload["_scheduled"]["schedule_id"], schedule_id)

    def test_concurrent_retries_create_only_one_schedule(self):
        schedules = Schedules(self.database)
        def add_same_request(_):
            return schedules.add(123, 123, "07:00", "Find a Toyota Camry in Lagos",
                                 request_id="telegram:123")
        with ThreadPoolExecutor(max_workers=4) as pool:
            schedule_ids = list(pool.map(add_same_request, range(8)))
        self.assertEqual(len(set(schedule_ids)), 1)
        self.assertEqual(len(schedules.list_for_user(123)), 1)


class TopicTests(unittest.TestCase):
    def test_vehicle_requests_and_contextual_refinements(self):
        self.assertTrue(is_car_related("Find a 2021 Mercedes GLE in Lagos"))
        self.assertTrue(is_car_related("Find a cheaper one", has_car_context=True))
        self.assertTrue(is_car_related("Lagos", has_car_context=True, awaiting_clarification=True))
        self.assertTrue(is_car_related("90 million", has_car_context=True, awaiting_clarification=True))
        self.assertFalse(is_car_related("Tell me a joke", has_car_context=True, awaiting_clarification=True))
        self.assertFalse(is_car_related("What's the weather in London?"))
        self.assertFalse(is_car_related("What's the weather in Lagos?", has_car_context=True))
        self.assertFalse(is_car_related("What is the price of bitcoin?", has_car_context=True))
        self.assertFalse(is_car_related("What is the price of bread?", has_car_context=True))

    def test_location_replies_use_car_context_and_clarification_state(self):
        for reply in ("Lagos, Nigeria.", "in Lagos, Nigeria", "Lagos Nigeria", "Abuja, Nigeria",
                      "Lagos, Lagos State, Nigeria", "Paris, France", "Kumasi", "I live in Warri, Nigeria",
                      "Lagos, Nigeria. ₦90m", "₦90m, Lagos, Nigeria"):
            with self.subTest(reply=reply):
                self.assertTrue(is_car_related(reply, has_car_context=True, awaiting_clarification=True))
                self.assertFalse(is_car_related(reply, has_car_context=False, awaiting_clarification=True))
        self.assertTrue(is_car_related("Lagos, Nigeria.", has_car_context=True))
        for unrelated in ("Tell me a joke, please", "What is the weather in Lagos, Nigeria?",
                          "How is the economy in Nigeria?", "Write a song, please", "Buy me a sandwich"):
            with self.subTest(unrelated=unrelated):
                self.assertFalse(is_car_related(unrelated, has_car_context=True, awaiting_clarification=True))

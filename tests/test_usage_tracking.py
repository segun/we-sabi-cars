from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.accounts import Accounts
from car_finder.agent import AgentExecutionError, AgentReply, ScheduleInterpretation, ScheduleReply
from car_finder.analytics import Analytics, RunUsage
from car_finder.database import Database
from car_finder.schedules import Schedules
from car_finder.service import ConversationService


def update(number, user_id, text, scheduled=None):
    result = {"update_id": number, "message": {"chat": {"id": user_id, "type": "private"},
                                               "from": {"id": user_id}, "text": text}}
    if scheduled:
        result["_scheduled"] = scheduled
    return result


class MeasuredFinder:
    model = "example-model"

    async def run(self, chat_id, user_id, text, *, photos=False, session_key=None):
        return AgentReply("I can help with that car.", "message", 0, [],
                          RunUsage(100, 10, 0, 20, 1, Decimal("0.01")))

    async def reset(self, chat_id, user_id):
        pass

    async def interpret_schedule(self, chat_id, user_id, text):
        interpretation = ScheduleInterpretation(
            action="create", message="", frequency="daily", local_time="07:00",
            timezone_name=None, criteria="Find a Toyota Camry in Lagos",
        )
        return ScheduleReply(interpretation, RunUsage(15, 0, 0, 5, 0, Decimal("0.001")))


class UsageTrackingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "test.db")
        self.accounts = Accounts(self.db)
        self.analytics = Analytics(self.db)
        self.schedules = Schedules(self.db)
        self.service = ConversationService(MeasuredFinder(), accounts=self.accounts,
                                           analytics=self.analytics, schedules=self.schedules)
        for user_id, name in ((42, "Olu"), (43, "Ada")):
            self.accounts.get_or_create(user_id, user_id)
            self.accounts.save_name(user_id, name)
            self.accounts.save_email(user_id, "customer@example.com")
        self.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=30))

    def tearDown(self):
        self.temp.cleanup()

    async def test_searches_customers_and_scheduled_runs_are_separate(self):
        await self.service.respond(update(1, 42, "Find a Toyota Camry in Lagos"))
        await self.service.respond(update(2, 42, "Find a cheaper one"))
        await self.service.respond(update(3, 42, "/new"))
        await self.service.respond(update(4, 42, "Find a Honda in Lagos"))
        await self.service.respond(update(5, 43, "Find a Lexus in Lagos"))
        await self.service.respond(update(6, 42, "Find a Toyota Camry every day at 7am"))
        schedule_id = self.schedules.list_for_user(42)[0]["schedule_id"]
        await self.service.respond(update(-1, 42, "Find a Toyota Camry in Lagos",
                                          {"schedule_id": schedule_id, "local_day": "2026-11-19"}))
        await self.service.respond(update(-2, 42, "Find a Toyota Camry in Lagos",
                                          {"schedule_id": schedule_id, "local_day": "2026-11-20"}))

        all_rows = self.analytics.tracking.breakdown()
        olu = self.analytics.tracking.breakdown(42)
        ada = self.analytics.tracking.breakdown(43)
        manual = [row for row in olu if row["kind"] == "manual"]
        scheduled = [row for row in olu if row["kind"] == "scheduled"]
        setup = [row for row in olu if row["kind"] == "schedule_setup"]
        self.assertEqual(sorted(row["input_tokens"] for row in manual), [100, 200])
        self.assertEqual(len(scheduled), 2)
        self.assertEqual({row["scheduled_day"] for row in scheduled}, {"2026-11-19", "2026-11-20"})
        self.assertTrue(all(row["schedule_id"] == schedule_id for row in scheduled))
        self.assertEqual((len(setup), setup[0]["input_tokens"], setup[0]["schedule_id"]), (1, 15, schedule_id))
        self.assertEqual((len(ada), ada[0]["input_tokens"]), (1, 100))
        self.assertEqual(sum(row["input_tokens"] for row in all_rows), self.analytics.report()["input_tokens"])
        self.assertEqual(sum(row["output_tokens"] for row in all_rows), self.analytics.report()["output_tokens"])

    def test_existing_usage_is_preserved_without_inventing_search_boundaries(self):
        self.analytics.record(42, "telegram:10", "example", "results", RunUsage(100, 0, 0, 10))
        self.analytics.record(42, "telegram:20", "example", "results", RunUsage(200, 0, 0, 20))
        self.analytics.record(42, "telegram:-123", "example", "results", RunUsage(30, 0, 0, 3))
        self.analytics.record(42, "telegram:30", "example", "schedule_create", RunUsage(7, 0, 0, 1))
        by_kind = {row["kind"]: row for row in self.analytics.tracking.breakdown(42)}
        self.assertEqual(by_kind["legacy_unknown"]["input_tokens"], 300)
        self.assertEqual(by_kind["legacy_scheduled"]["input_tokens"], 30)
        self.assertEqual(by_kind["legacy_schedule_setup"]["input_tokens"], 7)
        self.assertEqual(self.analytics.report()["input_tokens"], 337)

    def test_upgrade_keeps_rows_from_the_old_usage_table(self):
        database = Database(Path(self.temp.name) / "old.db")
        Accounts(database).get_or_create(77, 77)
        with database.transaction(write=True) as q:
            q.execute("""CREATE TABLE usage_events (
                event_id VARCHAR(36) PRIMARY KEY, user_id BIGINT NOT NULL, request_id VARCHAR(100) NOT NULL,
                occurred_at VARCHAR(40) NOT NULL, model VARCHAR(100) NOT NULL, outcome VARCHAR(32) NOT NULL,
                input_tokens BIGINT NOT NULL, cached_input_tokens BIGINT NOT NULL, cache_write_tokens BIGINT NOT NULL,
                output_tokens BIGINT NOT NULL, web_search_calls INT NOT NULL, estimated_usd VARCHAR(40)
            )""")
            q.execute("INSERT INTO usage_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      ("old-event", 77, "telegram:123", datetime.now(timezone.utc).isoformat(),
                       "model", "results", 53391, 0, 0, 2194, 1, "0.4459"))
        upgraded = Analytics(database)
        row = upgraded.tracking.breakdown(77)[0]
        self.assertEqual((row["kind"], row["input_tokens"], row["output_tokens"]),
                         ("legacy_unknown", 53391, 2194))
        self.assertEqual(Decimal(row["estimated_usd"]), Decimal("0.4459"))
        self.assertEqual(upgraded.report()["input_tokens"], 53391)

    def test_a_search_cannot_be_assigned_to_another_customer(self):
        search_id = self.analytics.tracking.active(42, "manual", "Find a Toyota")
        with self.assertRaises(ValueError):
            self.analytics.record(43, "other", "example", "results", RunUsage(5), search_id=search_id)
        self.assertEqual(self.analytics.report()["input_tokens"], 0)

    def test_concurrent_messages_share_the_same_active_search(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _: self.analytics.tracking.active(42, "manual", "Find a Toyota"), range(8)))
        self.assertEqual(len(set(ids)), 1)

    async def test_schedule_setup_followups_stay_together(self):
        class AskingFinder(MeasuredFinder):
            async def interpret_schedule(self, chat_id, user_id, text):
                if "7am" not in text:
                    result = ScheduleInterpretation(action="clarification", message="What time?", frequency="daily",
                                                    local_time=None, timezone_name=None,
                                                    criteria="Find a Toyota Camry in Lagos")
                else:
                    result = ScheduleInterpretation(action="create", message="", frequency="daily", local_time="07:00",
                                                    timezone_name=None, criteria="Find a Toyota Camry in Lagos")
                return ScheduleReply(result, RunUsage(15, 0, 0, 5, 0, Decimal("0.001")))

        service = ConversationService(AskingFinder(), accounts=self.accounts, analytics=self.analytics,
                                      schedules=self.schedules)
        self.assertIn("What time", (await service.respond(update(40, 42, "Schedule a Toyota search every day")))[1])
        self.assertIn("scheduled", (await service.respond(update(41, 42, "7am")))[1])
        rows = self.analytics.tracking.breakdown(42)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["kind"], rows[0]["runs"], rows[0]["input_tokens"]), ("schedule_setup", 2, 30))
        self.assertEqual(rows[0]["schedule_id"], self.schedules.list_for_user(42)[0]["schedule_id"])

    async def test_failed_search_tokens_are_attributed_to_its_search(self):
        class FailingFinder(MeasuredFinder):
            async def run(self, chat_id, user_id, text, *, photos=False, session_key=None):
                raise AgentExecutionError(RunUsage(25, 0, 0, 5))

        service = ConversationService(FailingFinder(), accounts=self.accounts, analytics=self.analytics)
        self.assertIn("couldn't complete", (await service.respond(update(42, 42, "Find a Toyota Camry")))[1])
        row = self.analytics.tracking.breakdown(42)[0]
        self.assertEqual((row["kind"], row["input_tokens"], row["output_tokens"], row["unpriced_runs"]),
                         ("manual", 25, 5, 1))

    async def test_greeting_is_not_saved_as_a_customer_name(self):
        first = update(50, 44, "Hi")
        self.assertIn("full name", (await self.service.respond(first))[1])
        self.assertIn("full name", (await self.service.respond(first))[1])  # Telegram retry
        self.assertIsNone(self.accounts.get(44).full_name)
        self.assertIn("full name", (await self.service.respond(update(51, 44, "Hi 👋")))[1])
        self.assertIsNone(self.accounts.get(44).full_name)
        self.assertIn("email", (await self.service.respond(update(52, 44, "Olusegun Akintayo")))[1])
        self.assertEqual(self.accounts.get(44).full_name, "Olusegun Akintayo")

        first_search = update(53, 45, "Find me a Toyota Prado")
        self.assertIn("full name", (await self.service.respond(first_search))[1])
        self.assertIn("full name", (await self.service.respond(first_search))[1])
        self.assertIsNone(self.accounts.get(45).full_name)


if __name__ == "__main__":
    unittest.main()

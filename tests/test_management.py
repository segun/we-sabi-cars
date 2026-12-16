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
        self.agent = FakeAgent()
        self.service = ConversationService(self.agent, accounts=self.accounts, analytics=self.analytics,
                                           schedules=self.schedules, management=self.management)

    def tearDown(self):
        self.temp.cleanup()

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

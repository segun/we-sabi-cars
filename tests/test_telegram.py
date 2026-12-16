import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx2

from car_finder.config import Settings
from car_finder.accounts import Accounts
from car_finder.agent import AgentReply
from car_finder.analytics import Analytics, RunUsage
from car_finder.database import Database
from car_finder.delivery import Delivery
from car_finder.schedules import Schedules
from car_finder.service import ConversationService, run_bot, worker
from car_finder.storage import Inbox
from car_finder.telegram import TelegramClient, TelegramError, split_message


def update(update_id, user_id, text):
    return {"update_id": update_id, "message": {
        "chat": {"id": user_id, "type": "private"}, "from": {"id": user_id}, "text": text,
    }}


class FakeFinder:
    def __init__(self):
        self.calls = []

    async def reply(self, chat, user, text):
        self.calls.append((chat, user, text))
        return "Answer to " + text

    async def reset(self, chat, user):
        self.calls.append((chat, user, "reset"))


class FakeProductFinder(FakeFinder):
    model = "gpt-6.2-astra"

    async def run(self, chat, user, text, *, session_key=None, before_search=None):
        self.calls.append((chat, user, text))
        return AgentReply("Found 5 listings", "results", 5, RunUsage())


class FakeBot:
    def __init__(self):
        self.sent = []
        self.fail_once = True

    async def typing(self, chat):
        pass

    async def send_message(self, chat, text):
        if self.fail_once:
            self.fail_once = False
            raise TelegramError("sendMessage", 429, 1)
        self.sent.append((chat, text))


class TelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_location_followup_reaches_agent_after_clarification(self):
        class LocationFinder(FakeProductFinder):
            async def run(self, chat, user, text, *, session_key=None, before_search=None):
                self.calls.append((chat, user, text))
                if len(self.calls) == 1:
                    return AgentReply("What city and country should I search in?", "clarification", 0, RunUsage())
                return AgentReply("Searching for your Toyota in Lagos, Nigeria.", "message", 0, RunUsage())

        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "product.db")
            accounts, finder = Accounts(database), LocationFinder()
            service = ConversationService(finder, accounts=accounts)
            await service.respond(update(1, 42, "/start"))
            await service.respond(update(2, 42, "/skip"))
            await service.respond(update(3, 42, "customer@example.com"))
            _, question = await service.respond(update(4, 42, "Find me a Toyota prado 2025 model"))
            self.assertIn("city and country", question.text)
            self.assertTrue(accounts.get(42).awaiting_clarification)
            _, unrelated = await service.respond(update(5, 42, "Tell me a joke, please"))
            self.assertIn("only help with cars", unrelated)
            self.assertEqual(len(finder.calls), 1)
            _, response = await service.respond(update(6, 42, "Lagos, Nigeria."))
            self.assertIn("Lagos, Nigeria", response.text)
            self.assertEqual(finder.calls[-1], (42, 42, "Lagos, Nigeria."))
            self.assertEqual(len(finder.calls), 2)

    async def test_registration_scope_filter_and_free_plan(self):
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "product.db")
            accounts, analytics, finder = Accounts(database), Analytics(database), FakeProductFinder()
            service = ConversationService(finder, accounts=accounts, analytics=analytics)
            self.assertIn("full name", (await service.respond(update(1, 42, "/start")))[1])
            self.assertIn("email", (await service.respond(update(2, 42, "Olusegun Akintayo")))[1])
            self.assertIn("valid email", (await service.respond(update(3, 42, "bad email")))[1])
            self.assertIn("Registration complete", (await service.respond(update(4, 42, "olu@example.com")))[1])
            self.assertIn("only help with cars", (await service.respond(update(5, 42, "Tell me a joke")))[1])
            self.assertEqual(finder.calls, [])
            for request in range(6, 7):
                _, delivery = await service.respond(update(request, 42, "Find a Mercedes GLE"))
                self.assertIsInstance(delivery, Delivery)
                self.assertIn("Olusegun Akintayo", delivery.text)
                service.finish_delivery(delivery, delivered=True)
            off_topic = await service.respond(update(10, 42, "What's the weather in Lagos?"))
            self.assertIn("only help with cars", off_topic[1])
            self.assertIn("reached", (await service.respond(update(9, 42, "Find a Toyota Camry")))[1])
            self.assertEqual(len(finder.calls), 1)
            self.assertEqual(analytics.report()["result_sets"], 1)

    async def test_free_limit_is_not_used_for_failed_delivery(self):
        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "product.db")
            accounts, finder = Accounts(database), FakeProductFinder()
            service = ConversationService(finder, accounts=accounts)
            await service.respond(update(1, 42, "/start"))
            await service.respond(update(2, 42, "/skip"))
            await service.respond(update(3, 42, "customer@example.com"))
            _, delivery = await service.respond(update(4, 42, "Find a Toyota Camry"))
            service.finish_delivery(delivery, delivered=False)
            self.assertEqual(accounts.used_today(42), 0)

    async def test_partial_agent_result_is_delivered_and_counts_as_one_search(self):
        class PartialFinder(FakeProductFinder):
            async def run(self, chat, user, text, *, session_key=None, before_search=None):
                return AgentReply("Partial listing https://example.com/car", "results", 1, RunUsage(10, 0, 0, 2))

        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "product.db")
            accounts, analytics = Accounts(database), Analytics(database)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, "Olu")
            accounts.save_email(42, "customer@example.com")
            service = ConversationService(PartialFinder(), accounts=accounts, analytics=analytics)
            _, delivery = await service.respond(update(1, 42, "Find a Toyota Camry"))
            service.finish_delivery(delivery, delivered=True)
            self.assertIn("https://example.com/car", delivery.text)
            self.assertEqual(accounts.used_today(42), 1)
            self.assertEqual(analytics.report()["result_sets"], 1)

    async def test_schedules_are_gated_by_plan_and_queued_with_separate_context(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "product.db"
            inbox = Inbox(path)
            self.addCleanup(inbox.close)
            database = Database(path)
            accounts, finder, schedules = Accounts(database), FakeProductFinder(), Schedules(database)
            service = ConversationService(finder, accounts=accounts, schedules=schedules)
            await service.respond(update(1, 42, "/start"))
            await service.respond(update(2, 42, "/skip"))
            await service.respond(update(3, 42, "customer@example.com"))
            denied = await service.respond(update(4, 42, "/schedule 07:00 | Find a Toyota Camry"))
            self.assertIn("scheduled searches", denied[1])
            accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=30))
            accepted = await service.respond(update(5, 42, "/schedule 07:00 | Find a Toyota Camry"))
            self.assertIn("scheduled", accepted[1])
            tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
            self.assertEqual(schedules.enqueue_due(tomorrow.replace(hour=12, minute=0)), 1)
            job = inbox.claim()
            _, response = await service.respond(job.payload)
            self.assertIn("Scheduled search", response.text)
            self.assertEqual(finder.calls[-1], (42, 42, "Find a Toyota Camry"))

    async def test_tier3_results_are_delivered_as_text(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "product.db"
            inbox, database = Inbox(path), Database(path)
            accounts, finder, bot = Accounts(database), FakeProductFinder(), FakeBot()
            bot.fail_once = False
            accounts.get_or_create(42, 42)
            accounts.save_name(42, "Olusegun")
            accounts.save_email(42, "customer@example.com")
            accounts.set_plan(42, "tier3_monthly", datetime.now(timezone.utc) + timedelta(days=30))
            inbox.ingest([update(1, 42, "Find a Mercedes GLE")])
            task = asyncio.create_task(worker(inbox, ConversationService(finder, accounts=accounts), bot))
            try:
                async with asyncio.timeout(4):
                    while not bot.sent:
                        await asyncio.sleep(0.05)
                self.assertEqual(finder.calls, [(42, 42, "Find a Mercedes GLE")])
                self.assertIn("Olusegun", bot.sent[0][1])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                inbox.close()

    async def test_old_queued_photos_and_invoices_are_retired_without_resending_text(self):
        class Bot(FakeBot):
            def __init__(self):
                super().__init__()
                self.invoices = []
                self.fail_once = False

            async def send_photo(self, *args):
                raise AssertionError("Removed photo feature must not send images")

            async def send_invoice(self, chat, invoice):
                self.invoices.append((chat, invoice))

        with TemporaryDirectory() as directory:
            inbox = Inbox(Path(directory) / "queue.db")
            bot = Bot()
            inbox.ingest([update(1, 42, "Find a car")])
            inbox.claim()
            invoice = {"title": "Tier 1", "amount": 1000}
            old_reply = json.dumps({"delivery_version": 1, "text": "Already sent",
                                    "photos": [{"url": "https://cdn.example/car.jpg"}], "invoice": invoice})
            inbox.prepare(1, old_reply)
            inbox.claim()
            inbox.part_sent(1, 1)
            inbox.retry(1)
            task = asyncio.create_task(worker(inbox, ConversationService(FakeFinder()), bot))
            try:
                async with asyncio.timeout(4):
                    while inbox.db.execute("SELECT COUNT(*) FROM telegram_inbox WHERE state!='done'").fetchone()[0]:
                        await asyncio.sleep(0.05)
                self.assertEqual(bot.invoices, [])
                self.assertEqual(bot.sent, [])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                inbox.close()

    async def test_polling_delivers_a_user_message_through_the_service(self):
        received = asyncio.Event()
        sent = []

        async def handle(request):
            import json
            method = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content)
            if method == "getUpdates":
                if body["offset"] == 0:
                    return httpx2.Response(200, json={"ok": True, "result": [update(1, 42, "Find a Camry")]})
                await asyncio.sleep(0.05)
                return httpx2.Response(200, json={"ok": True, "result": []})
            if method == "sendMessage":
                sent.append((body["chat_id"], body["text"]))
                received.set()
            return httpx2.Response(200, json={"ok": True, "result": True})

        with TemporaryDirectory() as directory:
            inbox = Inbox(Path(directory) / "bot.db")
            finder = FakeFinder()
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
                bot = TelegramClient("test-token", client)
                task = asyncio.create_task(run_bot(inbox, ConversationService(finder), bot, workers=2))
                try:
                    await asyncio.wait_for(received.wait(), timeout=4)
                    self.assertEqual(sent, [(42, "Answer to Find a Camry")])
                    self.assertEqual(inbox.offset(), 2)
                    self.assertEqual(finder.calls, [(42, 42, "Find a Camry")])
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    inbox.close()

    async def test_worker_retries_delivery_without_repeating_the_agent(self):
        with TemporaryDirectory() as directory:
            inbox = Inbox(Path(directory) / "bot.db")
            inbox.ingest([update(1, 42, "Find a Camry")])
            finder, bot = FakeFinder(), FakeBot()
            task = asyncio.create_task(worker(inbox, ConversationService(finder), bot))
            try:
                async with asyncio.timeout(4):
                    while not bot.sent:
                        await asyncio.sleep(0.05)
                self.assertEqual(bot.sent, [(42, "Answer to Find a Camry")])
                self.assertEqual(finder.calls, [(42, 42, "Find a Camry")])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                inbox.close()

    async def test_blocked_chat_does_not_retry_forever(self):
        class BlockedBot(FakeBot):
            async def send_message(self, chat, text):
                raise TelegramError("sendMessage", 403)

        with TemporaryDirectory() as directory:
            inbox = Inbox(Path(directory) / "bot.db")
            inbox.ingest([update(1, 42, "hello")])
            task = asyncio.create_task(worker(inbox, ConversationService(FakeFinder()), BlockedBot()))
            try:
                async with asyncio.timeout(4):
                    while inbox.db.execute("SELECT state FROM telegram_inbox WHERE update_id=1").fetchone()[0] != "done":
                        await asyncio.sleep(0.05)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                inbox.close()

    async def test_commands_and_private_access(self):
        finder = FakeFinder()
        service = ConversationService(finder, frozenset({42}))
        self.assertIn("cleared", (await service.respond(update(1, 42, "/new")))[1])
        self.assertEqual(finder.calls, [(42, 42, "reset")])
        self.assertIn("not available", (await service.respond(update(2, 99, "Hi")))[1])
        group = update(3, 42, "Hi")
        group["message"]["chat"]["type"] = "group"
        self.assertIsNone(await service.respond(group))

    async def test_telegram_adapter_and_error_do_not_expose_token(self):
        def handle(request):
            return httpx2.Response(401, json={"ok": False, "error_code": 401})

        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
            bot = TelegramClient("secret-token", client)
            with self.assertRaises(TelegramError) as caught:
                await bot.get_updates(0)
        self.assertEqual(caught.exception.code, 401)
        self.assertNotIn("secret-token", str(caught.exception))

    def test_split_uses_telegram_utf16_limit(self):
        text = "🚘" * 35 + "\n" + "A" * 60
        parts = split_message(text, limit=40)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(part.encode("utf-16-le")) // 2 <= 40 for part in parts))

    def test_telegram_polling_defaults_on_and_can_be_disabled(self):
        env = {"TELEGRAM_BOT_TOKEN": "bot", "OPENAI_API_KEY": "key"}
        self.assertTrue(Settings.from_env(env).telegram_polling_enabled)
        self.assertFalse(Settings.from_env({**env, "TELEGRAM_POLLING_ENABLED": "false"}).telegram_polling_enabled)
        with self.assertRaisesRegex(ValueError, "TELEGRAM_POLLING_ENABLED"):
            Settings.from_env({**env, "TELEGRAM_POLLING_ENABLED": "invalid"})

    def test_configuration_requires_both_keys(self):
        with self.assertRaises(ValueError):
            Settings.from_env({"OPENAI_API_KEY": "key"})
        settings = Settings.from_env({
            "TELEGRAM_BOT_TOKEN": "secret", "OPENAI_API_KEY": "key",
            "TELEGRAM_ALLOWED_USER_IDS": "42, 99",
            "PAYMENT_NGN_BANK": "Test account 0101234567",
        })
        self.assertEqual(settings.allowed_user_ids, frozenset({42, 99}))
        self.assertNotIn("secret", repr(settings))
        self.assertFalse(hasattr(settings, "payment_ngn_bank"))
        self.assertNotIn("0101234567", repr(settings))
        settings = Settings.from_env({
            "TELEGRAM_BOT_TOKEN": "bot", "OPENAI_API_KEY": "key", "MYSQL_HOST": "mysql",
            "MYSQL_PASSWORD": "p@ss/word", "MYSQL_USER": "app", "MYSQL_DATABASE": "cars",
        })
        db = Database(settings.database_url)
        self.assertEqual(db.options["password"], "p@ss/word")

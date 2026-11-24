import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
import uuid

from car_finder.accounts import Accounts
from car_finder.agent import AgentReply
from car_finder.analytics import RunUsage
from car_finder.database import Database
from car_finder.marketing import Marketing
from car_finder.service import ConversationService, worker
from car_finder.storage import Inbox
from car_finder.telegram import TelegramError


class Finder:
    model = "test"
    async def run(self, chat, user, text, *, photos=False, session_key=None):
        listing = {"url":"https://example.com/car/1"}
        return AgentReply("A match: https://example.com/car/1\n" + "x" * 5000,
                          "results", 1, [], RunUsage(), [listing])


class Bot:
    def __init__(self):
        self.sent = []
    async def typing(self, chat):
        pass
    async def send_message(self, chat, text):
        if self.sent:
            raise TelegramError("sendMessage", 403)
        self.sent.append(text)


class MarketingDeliveryTests(IsolatedAsyncioTestCase):
    async def test_a_listing_delivered_before_a_later_message_failure_is_counted_once(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "app.db"
            database, inbox = Database(path), Inbox(path)
            accounts, marketing = Accounts(database), Marketing(database)
            accounts.get_or_create(42,42)
            token = uuid.uuid4().hex
            marketing.visit({"token":token,"source":"meta","campaign":"launch","content":"a"})
            marketing.link(42, token)
            accounts.mark_verified_email(42,"customer@example.com",channel="telegram")
            inbox.ingest([{"update_id":1,"message":{"chat":{"id":42,"type":"private"},
                          "from":{"id":42},"text":"Find a Toyota Camry"}}])
            bot = Bot()
            task = asyncio.create_task(worker(inbox, ConversationService(Finder(), accounts=accounts), bot))
            try:
                async with asyncio.timeout(4):
                    while inbox.db.execute("SELECT state FROM telegram_inbox WHERE update_id=1").fetchone()[0] != "done":
                        await asyncio.sleep(.02)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                inbox.close()
            self.assertIn("https://example.com/car/1", bot.sent[0])
            row = next(row for row in marketing.report()["rows"] if row["source"] == "meta")
            self.assertEqual(row["first_searches"], 1)
            self.assertEqual(accounts.used_today(42), 0)

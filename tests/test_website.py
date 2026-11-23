import asyncio
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import uuid

from car_finder.accounts import Accounts
from car_finder.admin_web import AdminApplication
from car_finder.agent import AgentReply
from car_finder.analytics import Analytics, RunUsage
from car_finder.database import Database
from car_finder.email_otp import EmailOTP
from car_finder.management import Management
from car_finder.schedules import Schedules
from car_finder.service import ConversationService, worker
from car_finder.storage import Inbox
from car_finder.website import WebsiteApplication, WebsiteHandler
from car_finder.website_store import WebsiteStore


class Finder:
    model = "test"

    def __init__(self):
        self.calls = []

    async def run(self, chat, user, text, *, photos=False, session_key=None):
        self.calls.append((chat, user, text, session_key))
        listings = [{"url": f"https://example.com/listing/{number}", "vin": ""} for number in range(5)]
        return AgentReply("Found 5 Toyotas.\n" + "\n".join(item["url"] for item in listings),
                          "results", 5, [], RunUsage(10, 0, 0, 2), listings)

    async def reset(self, chat, user):
        pass


class NoTelegram:
    async def typing(self, chat):
        raise AssertionError("Website chats must not use Telegram")

    async def send_message(self, chat, text):
        raise AssertionError("Website replies must not use Telegram")


class WebsiteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "website.db"
        self.db = Database(self.path)
        self.accounts = Accounts(self.db)
        self.store = WebsiteStore(self.db)
        self.inbox = Inbox(self.path)
        self.analytics = Analytics(self.db)
        self.management = Management(self.db)
        self.schedules = Schedules(self.db)
        self.finder = Finder()
        self.service = ConversationService(self.finder, accounts=self.accounts, analytics=self.analytics,
                                           schedules=self.schedules, management=self.management)

    def tearDown(self):
        self.inbox.close()
        self.temp.cleanup()

    def register(self):
        token = self.store.register("Olu", "olu@example.com", "correct horse battery")
        return token, self.store.session(token)["user_id"]

    def test_registration_requires_email_password_and_supports_sign_in(self):
        for email in ("", "bad email"):
            with self.assertRaisesRegex(ValueError, "email"):
                self.store.register("Olu", email, "correct horse battery")
        with self.assertRaisesRegex(ValueError, "password"):
            self.store.register("Olu", "olu@example.com", "short")
        token, user_id = self.register()
        self.assertEqual(self.accounts.channel(user_id), "website")
        self.assertEqual(self.accounts.get(user_id).email, "olu@example.com")
        with self.db.transaction() as q:
            row = q.execute("SELECT password_hash FROM website_accounts WHERE user_id=?", (user_id,)).fetchone()
            self.assertNotIn("correct horse battery", row["password_hash"])
        with self.assertRaisesRegex(ValueError, "already"):
            self.store.register("", "OLU@example.com", "another password")
        with self.assertRaisesRegex(ValueError, "Incorrect"):
            self.store.login("olu@example.com", "wrong password")
        self.store.logout(token)
        self.assertIsNone(self.store.session(token))
        new_token = self.store.login("OLU@example.com", "correct horse battery")
        self.assertEqual(self.store.session(new_token)["user_id"], user_id)
        self.accounts.save_email(user_id, "new@example.com")
        self.assertEqual(self.store.session(self.store.login("new@example.com", "correct horse battery"))["user_id"], user_id)

    async def test_website_chat_uses_shared_worker_and_tracks_source(self):
        _, user_id = self.register()
        client_id = str(uuid.uuid4())
        self.assertTrue(self.store.enqueue(user_id, "Find a Toyota in Lagos", client_id))
        self.assertFalse(self.store.enqueue(user_id, "Find a Toyota in Lagos", client_id))
        self.assertTrue(self.store.messages(user_id)[1])
        task = asyncio.create_task(worker(self.inbox, self.service, NoTelegram(), self.store))
        try:
            async with asyncio.timeout(5):
                while len(self.store.messages(user_id)[0]) < 2:
                    await asyncio.sleep(.03)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        messages, pending = self.store.messages(user_id)
        self.assertEqual([item["role"] for item in messages], ["user", "assistant"])
        self.assertIn("Olu", messages[1]["text"])
        self.assertFalse(pending)
        self.assertEqual(self.accounts.used_today(user_id), 1)
        self.assertEqual(self.analytics.report()["input_tokens"], 10)
        self.assertEqual(self.management.dashboard()["users"][0]["channel"], "website")

    async def test_website_scheduled_search_and_admin_reply(self):
        _, user_id = self.register()
        due = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=1)
        self.accounts.set_plan(user_id, "tier2_monthly", due + timedelta(days=1))
        schedule = self.schedules.add(user_id, user_id, "07:00", "Find a Toyota in Lagos", now=due - timedelta(days=1))
        self.assertEqual(self.schedules.enqueue_due(due), 1)
        task = asyncio.create_task(worker(self.inbox, self.service, NoTelegram(), self.store))
        try:
            async with asyncio.timeout(5):
                while not self.store.messages(user_id)[0]:
                    await asyncio.sleep(.03)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertIn("Scheduled search", self.store.messages(user_id)[0][0]["text"])
        self.assertEqual(self.finder.calls[0][3], schedule)
        sent = []
        admin = AdminApplication(self.db, "owner", "long-test-password", sender=lambda *args: sent.append(args))
        admin.send_message(user_id, "Your payment is being reviewed.")
        self.assertEqual(sent, [])
        self.assertEqual(self.store.messages(user_id)[0][-1]["role"], "admin")
        self.assertEqual(self.management.messages(user_id)[0]["status"], "sent")

    async def test_repeated_scheduled_results_are_not_delivered_to_website(self):
        _, user_id = self.register()
        due = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=1)
        self.accounts.set_plan(user_id, "tier2_monthly", due + timedelta(days=4))
        self.schedules.add(user_id, user_id, "07:00", "Find a Toyota in Lagos", now=due - timedelta(days=1))
        task = asyncio.create_task(worker(self.inbox, self.service, NoTelegram(), self.store))
        try:
            self.assertEqual(self.schedules.enqueue_due(due), 1)
            async with asyncio.timeout(5):
                while len(self.store.messages(user_id)[0]) < 1:
                    await asyncio.sleep(.02)
            first = self.store.messages(user_id)[0][0]["text"]
            self.assertIn("https://example.com/listing/0", first)
            self.assertEqual(self.schedules.enqueue_due(due + timedelta(days=1)), 1)
            async with asyncio.timeout(5):
                while len(self.store.messages(user_id)[0]) < 2:
                    await asyncio.sleep(.02)
            second = self.store.messages(user_id)[0][-1]["text"]
            self.assertIn("couldn't verify any new listings", second)
            self.assertNotIn("https://example.com/listing/0", second)
            self.assertEqual(self.accounts.used_today(user_id), 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_website_bank_payment_when_telegram_uses_stars(self):
        _, user_id = self.register()
        self.management.save_payment_configuration({"payment_method": "stars",
                                                     "ngn_bank": "Example Bank\nAccount: 123"})

        def update(number, text):
            return {"update_id": number, "_channel": "website", "message": {
                "chat": {"id": user_id, "type": "private"}, "from": {"id": user_id}, "text": text}}

        _, plans = await self.service.respond(update(100, "/pay"))
        self.assertIn("/pay_tier2_monthly_ngn", plans)
        _, instructions = await self.service.respond(update(101, "/pay_tier2_monthly_ngn"))
        payment = self.management.payments()[0]
        self.assertIn("Example Bank", instructions)
        self.assertIn(payment["reference"], instructions)
        await self.service.respond(update(102, f"/paid {payment['reference']} 250000"))
        self.management.review_payment(payment["reference"], "admin", approve=True)
        self.assertEqual(self.accounts.get(user_id).plan.code, "tier2_monthly")
        self.assertEqual(self.management.payment_configuration()["payment_method"], "stars")

    async def test_email_is_required_for_new_and_existing_telegram_users(self):
        def update(number, text):
            return {"update_id": number, "message": {"chat": {"id": 42, "type": "private"},
                                                       "from": {"id": 42}, "text": text}}
        await self.service.respond(update(1, "/start"))
        await self.service.respond(update(2, "/skip"))
        self.assertIn("email", (await self.service.respond(update(3, "/skip")))[1].lower())
        self.assertEqual(self.finder.calls, [])
        self.assertIn("Registration complete", (await self.service.respond(update(4, "olu@example.com")))[1])
        self.accounts.save_email(42, None)  # A legacy registration that skipped email.
        self.assertIn("email", (await self.service.respond(update(5, "Find a Toyota")))[1].lower())
        self.assertIn("email", (await self.service.respond(update(51, "/admin I need help")))[1].lower())
        self.assertEqual(self.management.messages(42), [])
        self.assertEqual(self.finder.calls, [])
        self.assertIn("Email saved", (await self.service.respond(update(6, "olu@example.com")))[1])
        await self.service.respond(update(7, "/editprofile"))
        await self.service.respond(update(8, "/skip"))
        await self.service.respond(update(9, "/skip"))
        self.assertEqual(self.accounts.get(42).email, "olu@example.com")


class WebsiteHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        database = Database(Path(self.temp.name) / "web.db")
        self.codes = []
        self.otp = EmailOTP(database, "test-otp-secret-" * 4, sender=lambda email, code: self.codes.append((email, code)))
        self.app = WebsiteApplication(database, secure_cookie=True, otp=self.otp)
        self.cookie = self.csrf = ""

    def tearDown(self):
        self.temp.cleanup()

    def request(self, method, path, data=None, *, cookie=None, csrf=None):
        handler = WebsiteHandler.__new__(WebsiteHandler)
        handler.server = SimpleNamespace(application=self.app)
        handler.command, handler.path, handler.request_version = method, path, "HTTP/1.1"
        handler.requestline, handler.client_address = f"{method} {path} HTTP/1.1", ("127.0.0.1", 12345)
        handler.headers = Message()
        handler.headers["Cookie"] = self.cookie if cookie is None else cookie
        handler.headers["X-CSRF-Token"] = self.csrf if csrf is None else csrf
        payload = json.dumps(data).encode() if data is not None else b""
        if data is not None:
            handler.headers["Content-Type"] = "application/json"
            handler.headers["Content-Length"] = str(len(payload))
        handler.rfile, handler.wfile = BytesIO(payload), BytesIO()
        (handler.do_GET if method == "GET" else handler.do_POST)()
        head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
        lines = head.decode().split("\r\n")
        status = int(lines[0].split()[1])
        headers = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
        return status, headers, json.loads(body) if headers.get("Content-Type", "").startswith("application/json") else body

    def test_registration_csrf_sessions_and_static_pages(self):
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/chat")[0], 200)
        self.assertEqual(self.request("GET", "/api/messages")[0], 401)
        self.assertEqual(self.request("POST", "/api/register", {"email": "", "password": "12345678"})[0], 410)
        self.assertEqual(self.request("POST", "/api/auth/start", {"email": ""})[0], 400)
        status, _, body = self.request("POST", "/api/auth/start", {"name": "Olu", "email": "olu@example.com"})
        self.assertEqual(status, 200)
        challenge = body["challenge"]
        self.assertEqual(self.request("POST", "/api/auth/verify", {"challenge": challenge, "code": "wrong"})[0], 400)
        status, headers, body = self.request("POST", "/api/auth/verify", {"challenge": challenge, "code": self.codes[-1][1]})
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("Secure", headers["Set-Cookie"])
        self.cookie, self.csrf = headers["Set-Cookie"].split(";", 1)[0], body["csrf"]
        message = {"text": "Find a Toyota in Lagos", "message_id": str(uuid.uuid4())}
        self.assertEqual(self.request("POST", "/api/messages", message, csrf="wrong")[0], 403)
        self.assertEqual(self.request("POST", "/api/messages", message)[0], 202)
        self.assertEqual(self.request("GET", "/api/messages")[2]["messages"][0]["text"], message["text"])
        self.assertEqual(self.request("POST", "/api/logout", {})[0], 200)
        self.assertEqual(self.request("GET", "/api/messages")[0], 401)
        self.cookie = self.csrf = ""
        self.assertEqual(self.request("POST", "/api/login", {"email": "olu@example.com", "password": "correct horse battery"})[0], 410)
        status, _, body = self.request("POST", "/api/auth/start", {"email": "OLU@example.com"})
        self.assertEqual(status, 200)
        self.assertEqual(self.request("POST", "/api/auth/verify", {"challenge": body["challenge"], "code": self.codes[-1][1]})[0], 200)

    def test_public_plans_expose_payment_based_vin_allowances(self):
        status, _, body = self.request("GET", "/api/plans")
        self.assertEqual(status, 200)
        plans = {plan["code"]: plan for plan in body["plans"]}
        self.assertEqual([plans[code]["vin_checks_per_payment"] for code in
                          ("free", "tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly")],
                         [0, 7, 30, 150, None])
        self.assertTrue(all("daily_vin_checks" not in plan for plan in plans.values()))

    def test_verified_telegram_subscription_links_during_website_sign_in(self):
        accounts = self.app.accounts
        accounts.get_or_create(42, 42)
        accounts.save_name(42, "Olu")
        accounts.save_email(42, "olu@example.com")
        accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=20))
        challenge = self.otp.issue("telegram", "olu@example.com", user_id=42)
        proof = self.otp.verify(challenge, self.codes[-1][1], purpose="telegram", user_id=42)
        accounts.mark_verified_email(42, proof["email_key"], channel="telegram")
        status, _, body = self.request("POST", "/api/auth/start", {"email": "olu@example.com"})
        self.assertEqual(status, 200)
        status, headers, body = self.request("POST", "/api/auth/verify", {
            "challenge": body["challenge"], "code": self.codes[-1][1]})
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        session = self.request("GET", "/api/session")[2]
        self.assertTrue(session["linked"])
        website_id = self.app.store.session(self.cookie.split("=", 1)[1])["user_id"]
        self.assertEqual(accounts.get(website_id).plan.code, "tier2_monthly")
        self.assertEqual(accounts.get(website_id).full_name, "Olu")


if __name__ == "__main__":
    unittest.main()

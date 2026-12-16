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
from car_finder.delivery import Delivery
from car_finder.email_otp import EmailOTP
from car_finder.management import Management
from car_finder.schedules import Schedules
from car_finder.service import ConversationService, run_bot, worker
from car_finder.storage import Inbox
from car_finder.website import WebsiteApplication, WebsiteHandler
from car_finder.website_store import WebsiteStore


class Finder:
    model = "test"

    def __init__(self):
        self.calls = []

    async def run(self, chat, user, text, *, session_key=None):
        self.calls.append((chat, user, text, session_key))
        listings = [{"url": f"https://example.com/listing/{number}", "vin": ""} for number in range(5)]
        return AgentReply("Found 5 Toyotas.\n" + "\n".join(item["url"] for item in listings),
                          "results", 5, RunUsage(10, 0, 0, 2), listings)

    async def reset(self, chat, user):
        pass


class NoTelegram:
    async def get_updates(self, offset):
        raise AssertionError("Disabled Telegram polling must not request updates")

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

    def test_past_messages_keep_text_without_exposing_removed_photo_links(self):
        _, user_id = self.register()
        old_message = json.dumps({"delivery_version": 1, "text": "Found a car",
                                  "photos": [{"url": "https://cdn.example/car.jpg"}]})
        with self.db.transaction(write=True) as q:
            q.execute("INSERT INTO website_messages(message_id, user_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
                      ("old-message", user_id, "assistant", old_message, "2026-11-01T00:00:00+00:00"))
        messages, _ = self.store.messages(user_id)
        self.assertEqual(messages[0]["text"], "Found a car")
        self.assertNotIn("photos", messages[0])
        self.assertNotIn("cdn.example", json.dumps(messages))

    async def test_website_chat_uses_shared_worker_and_tracks_source_without_polling(self):
        _, user_id = self.register()
        client_id = str(uuid.uuid4())
        self.assertTrue(self.store.enqueue(user_id, "Find a Toyota in Lagos", client_id))
        self.assertFalse(self.store.enqueue(user_id, "Find a Toyota in Lagos", client_id))
        self.assertTrue(self.store.messages(user_id)[1])
        task = asyncio.create_task(run_bot(self.inbox, self.service, NoTelegram(), workers=1,
                                           website_store=self.store, poll_telegram=False))
        try:
            async with asyncio.timeout(5):
                while len(self.store.messages(user_id)[0]) < 2:
                    if task.done():
                        task.result()
                    await asyncio.sleep(.03)
            self.assertFalse(task.done())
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

    def test_website_history_retires_old_automated_payment_details_only(self):
        _, user_id = self.register()
        text = "Transfer to:\nExample Bank\nUse this exact payment narration/reference: ABC"
        self.store.enqueue(user_id, text, str(uuid.uuid4()))
        self.store.deliver(user_id, 123, Delivery(text))
        self.store.send_admin(user_id, str(uuid.uuid4()), text)
        messages, _ = self.store.messages(user_id)
        by_role = {row["role"]: row["text"] for row in messages}
        self.assertEqual(by_role["user"], text)
        self.assertEqual(by_role["admin"], text)
        self.assertNotIn("Example Bank", by_role["assistant"])
        self.assertIn("/pay", by_role["assistant"])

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
            self.assertIn("couldn't find any new listings", second)
            self.assertNotIn("https://example.com/listing/0", second)
            self.assertEqual(self.accounts.used_today(user_id), 1)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_old_commands_only_open_the_site_picker(self):
        _, user_id = self.register()
        for number, text in enumerate(("/pay", "/pay_tier2_monthly_ngn", "/paid OLD 250000", "/stars")):
            _, message = await self.service.respond({"update_id": number, "_channel": "website", "message": {
                "chat": {"id": user_id, "type": "private"}, "from": {"id": user_id}, "text": text}})
            self.assertIn("/pay", message)
            self.assertNotIn("transfer", message.lower())
        self.assertEqual(self.management.payments(), [])
        self.assertEqual(self.accounts.get(user_id).plan.code, "free")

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

    def test_only_loopback_sandbox_chat_allows_the_bachs_overlay(self):
        def policy(path="/chat"):
            return self.request("GET", path)[1]["Content-Security-Policy"]

        self.assertNotIn("bachs.io", policy())
        self.app.payments.settings = SimpleNamespace(environment="sandbox")
        self.assertNotIn("bachs.io", policy())
        self.app.payments.origin = "http://localhost:8000"
        self.assertIn("script-src 'self' https://checkout.bachs.io/bachs.js;", policy())
        self.assertIn("frame-src https://sandbox-checkout.bachs.io;", policy())
        self.assertNotIn("bachs.io", policy("/"))
        self.app.payments.settings = SimpleNamespace(environment="production")
        self.assertNotIn("bachs.io", policy())
        self.assertNotIn("unsafe-inline", policy())

    def test_registration_csrf_sessions_and_static_pages(self):
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.request("GET", "/chat")[0], 200)
        self.assertEqual(self.request("GET", "/api/messages")[0], 401)
        self.assertEqual(self.request("POST", "/api/register", {"email": "", "password": "12345678"})[0], 410)
        self.assertEqual(self.request("POST", "/api/auth/start", {"email": ""})[0], 400)
        status, _, body = self.request("POST", "/api/auth/start", {"email": "olu@example.com"})
        self.assertEqual(status, 200)
        challenge = body["challenge"]
        self.assertEqual(self.request("POST", "/api/auth/verify", {"challenge": challenge, "code": "wrong"})[0], 400)
        status, headers, body = self.request("POST", "/api/auth/verify", {"challenge": challenge, "code": self.codes[-1][1]})
        self.assertEqual(status, 200)
        self.assertTrue(body["name_required"])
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

    def test_email_sign_in_collects_name_only_once_after_verification(self):
        self.assertEqual(self.request("POST", "/api/profile/name", {"name": "Olu Akintayo"})[0], 401)
        status, _, body = self.request("POST", "/api/auth/start", {
            "email": "olu@example.com", "name": "Ignored before verification"})
        self.assertEqual(status, 200)
        status, headers, result = self.request("POST", "/api/auth/verify", {
            "challenge": body["challenge"], "code": self.codes[-1][1]})
        self.assertEqual(status, 200)
        self.assertTrue(result["name_required"])
        self.cookie, self.csrf = headers["Set-Cookie"].split(";", 1)[0], result["csrf"]
        session = self.request("GET", "/api/session")[2]
        self.assertTrue(session["authenticated"])
        self.assertTrue(session["name_required"])
        self.assertIsNone(session["name"])
        user_id = self.app.store.session(self.cookie.split("=", 1)[1])["user_id"]
        self.assertEqual(self.request("POST", "/api/profile/name", {"name": "Olu Akintayo"}, csrf="wrong")[0], 403)
        for invalid in ("", "  ", "hello", "/skip", None):
            self.assertEqual(self.request("POST", "/api/profile/name", {"name": invalid})[0], 400)
        self.assertEqual(self.request("POST", "/api/profile/name", {"name": "  Olu Akintayo  "})[2]["name"], "Olu Akintayo")
        session = self.request("GET", "/api/session")[2]
        self.assertEqual(session["name"], "Olu Akintayo")
        self.assertFalse(session["name_required"])
        self.assertEqual(self.app.accounts.get(user_id).registration_state, "complete")
        self.assertEqual(self.request("POST", "/api/profile/name", {"name": "Different Name"})[2]["name"], "Olu Akintayo")

        self.assertEqual(self.request("POST", "/api/logout", {})[0], 200)
        self.cookie = self.csrf = ""
        status, _, body = self.request("POST", "/api/auth/start", {"email": "OLU@example.com"})
        self.assertEqual(status, 200)
        status, headers, result = self.request("POST", "/api/auth/verify", {
            "challenge": body["challenge"], "code": self.codes[-1][1]})
        self.assertEqual(status, 200)
        self.assertFalse(result["name_required"])
        self.cookie, self.csrf = headers["Set-Cookie"].split(";", 1)[0], result["csrf"]
        self.assertEqual(self.app.store.session(self.cookie.split("=", 1)[1])["user_id"], user_id)
        self.assertEqual(self.request("GET", "/api/session")[2]["name"], "Olu Akintayo")

    def test_public_plans_expose_usd_totals_and_separate_vin(self):
        status, _, body = self.request("GET", "/api/plans")
        self.assertEqual(status, 200)
        plans = {plan["code"]: plan for plan in body["plans"]}
        self.assertEqual([plans[code]["price_usd"] for code in
                          ("free", "tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly")],
                         ["0.00", "5.00", "15.00", "30.00", "100.00"])
        self.assertEqual(body["vin_price_usd"], "1.50")
        self.assertTrue(all("price_ngn" not in plan and "vin_checks_per_payment" not in plan for plan in plans.values()))
        self.assertTrue(all("daily_vin_checks" not in plan for plan in plans.values()))
        self.assertTrue(all("listing_photos" not in plan for plan in plans.values()))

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
        self.assertFalse(body["name_required"])
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        session = self.request("GET", "/api/session")[2]
        self.assertTrue(session["linked"])
        website_id = self.app.store.session(self.cookie.split("=", 1)[1])["user_id"]
        self.assertEqual(accounts.get(website_id).plan.code, "tier2_monthly")
        self.assertEqual(accounts.get(website_id).full_name, "Olu")
        # Previously linked accounts can have a missing website name; use the
        # existing Telegram name rather than asking the same person again.
        with self.app.store.db.transaction(write=True) as q:
            q.execute("UPDATE customers SET full_name=NULL WHERE user_id=?", (website_id,))
        session = self.request("GET", "/api/session")[2]
        self.assertEqual(session["name"], "Olu")
        self.assertFalse(session["name_required"])


if __name__ == "__main__":
    unittest.main()

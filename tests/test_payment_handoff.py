from payment_fixtures import Provider
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from urllib.parse import urlsplit
from unittest.mock import AsyncMock, patch
import uuid

from car_finder.accounts import Accounts
from car_finder.admin_web import AdminApplication
from car_finder.agent import AgentReply
from car_finder.analytics import RunUsage
from car_finder.config import website_public_origin
from car_finder.database import Database
from car_finder.email_otp import EmailOTP
from car_finder.management import Management
from car_finder.service import ConversationService, worker
from car_finder.storage import Inbox
from car_finder.telegram import TelegramError
from car_finder.website import WebsiteApplication, WebsiteHandler
from car_finder.website_store import WebsiteStore, token_hash


def telegram_update(number, text, user_id=42):
    return {"update_id": number, "message": {"chat": {"id": user_id, "type": "private"},
                                              "from": {"id": user_id}, "text": text}}


class NoTelegram:
    async def typing(self, chat):
        raise AssertionError("Website messages must not be delivered through Telegram")

    async def send_message(self, chat, text):
        raise AssertionError("Website messages must not be delivered through Telegram")


class HandoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "app.db"
        self.db = Database(self.path)
        self.accounts = Accounts(self.db)
        self.store = WebsiteStore(self.db)
        self.management = Management(self.db)
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        self.accounts.mark_verified_email(42, "olu@example.com", channel="telegram")
        self.service = ConversationService(object(), accounts=self.accounts, management=self.management,
                                           website_store=self.store, website_public_url="https://nextline.chat")

    def tearDown(self):
        self.temp.cleanup()

    async def test_telegram_payment_commands_send_a_link_instead_of_bank_details(self):
        for number, command in enumerate(("/pay", "/pay tier2_monthly NGN", "/pay_tier1_weekly_ngn"), 1):
            _, message = await self.service.respond(telegram_update(number, command))
            link = next(part for part in message.split() if part.startswith("https://"))
            parsed = urlsplit(link)
            self.assertEqual((parsed.scheme, parsed.netloc, parsed.path), ("https", "nextline.chat", "/chat"))
            self.assertTrue(parsed.fragment.startswith("pay="))
            self.assertNotIn("Example Bank", message)
            self.assertNotIn("₦", message)
            self.assertIn("expires in 10 minutes", message)
        self.assertEqual(self.management.payments(), [])

        for number, command in enumerate(("/stars", "/stars_tier2_monthly", "/plans", "/paid OLD 120", "/terms"), 4):
            _, message = await self.service.respond(telegram_update(number, command))
            self.assert_payment_link_for(message)
            self.assertNotRegex(message, r"(?i)stars|bank|bachs|invoice|transfer|\$|₦|tier")

    async def test_retired_replies_in_the_queue_become_website_links(self):
        inbox = Inbox(self.path)
        self.addCleanup(inbox.close)
        bot = SimpleNamespace(send_message=AsyncMock())
        for number, reply in enumerate((
            "Transfer to:\nExample Bank\nUse this exact payment narration/reference: ABC",
            json.dumps({"delivery_version": 1, "text": "Invoice 500", "invoice": {"amount": 500}}),
        ), 1):
            inbox.ingest([telegram_update(number, "/pay")])
            inbox.claim()
            inbox.prepare(number, reply)
            task = asyncio.create_task(worker(inbox, self.service, bot))
            try:
                async with asyncio.timeout(4):
                    while bot.send_message.await_count < number:
                        await asyncio.sleep(.02)
                message = bot.send_message.await_args.args[1]
                self.assert_payment_link_for(message)
                self.assertNotRegex(message, r"(?i)Example Bank|Invoice 500|Transfer to")
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_fair_use_pause_only_affects_manual_searches(self):
        Provider(self.accounts).pay(42, "tier3_monthly")

        class Search:
            async def run(self, chat, user, text, *, before_search=None, session_key=None):
                result = before_search() if before_search else None
                return AgentReply(result or "No matches", "no_results", 0, RunUsage())

        self.service.agent = Search()
        until = datetime.now(timezone.utc) + timedelta(minutes=15)
        with patch.object(self.accounts, "check_fair_use", side_effect=[(None, True), (until, False)]) as check:
            prompt = "Find a 2021 Toyota Camry in Lagos"
            _, warning = await self.service.respond(telegram_update(1, prompt))
            self.assertIn("slow down", warning.text)
            _, pause = await self.service.respond(telegram_update(2, prompt))
            self.assertIn("paused until", pause.text)
            _, scheduled = await self.service.respond(telegram_update(3, prompt) | {
                "_scheduled": {"schedule_id": "test", "local_day": "2026-12-15"}})
            self.assertIn("Scheduled search", scheduled.text)
            self.assertIn("No matches", scheduled.text)
            self.assertEqual(check.call_count, 2)
            self.assertEqual(self.accounts.used_today(42), 0)

    async def test_missing_store_and_unverified_or_blocked_users_never_receive_a_link(self):
        no_store = ConversationService(object(), accounts=self.accounts, management=self.management)
        self.assertIn("temporarily unavailable", (await no_store.respond(telegram_update(1, "/pay")))[1])
        self.accounts.get_or_create(43, 43)
        self.accounts.save_name(43, "Ada")
        self.accounts.save_email(43, "ada@example.com")
        _, denied = await self.service.respond(telegram_update(2, "/pay", 43))
        self.assertIn("verify", denied)
        self.assertNotIn("/chat#pay=", denied)
        self.accounts.set_blocked(42, True)
        _, denied = await self.service.respond(telegram_update(3, "/pay"))
        self.assertIn("blocked", denied)
        self.assertNotIn("/chat#pay=", denied)
        _, support = await self.service.respond(telegram_update(4, "/paysupport Please unblock me"))
        self.assertIn("sent to the administrator", support)
        self.assertNotIn("/chat#pay=", support)

    def assert_payment_link_for(self, message, user_id=42):
        link = next(part for part in message.split() if part.startswith("https://"))
        parsed = urlsplit(link)
        self.assertEqual((parsed.netloc, parsed.path), ("nextline.chat", "/chat"))
        self.assertTrue(parsed.fragment.startswith("pay="))
        self.assertEqual(self.store.consume_payment_handoff(parsed.fragment[4:])["telegram_user_id"], user_id)
        self.assertIn("expires in 10 minutes", message)

    async def test_paysupport_handles_messages_without_checkout_in_telegram(self):
        _, help_text = await self.service.respond(telegram_update(11, "/paysupport"))
        self.assertIn("/admin", help_text)
        self.assertNotIn("transfer", help_text)
        self.assert_payment_link_for(help_text)
        self.assertEqual(self.management.messages(42), [])

        _, confirmation = await self.service.respond(telegram_update(12, "/paysupport My transfer is missing"))
        self.assertIn("sent to the administrator", confirmation)
        self.assertEqual(self.management.messages(42)[0]["body"], "My transfer is missing")
        self.assertNotIn("checkout", confirmation)

    async def test_exhausted_free_search_and_vin_offer_payment_link(self):
        self.assertTrue(self.accounts.reserve_result(42, "search-used"))
        self.accounts.finish_result("search-used", delivered=True)
        _, search = await self.service.respond(telegram_update(13, "Find a Toyota Camry in Lagos"))
        self.assertIn("daily limit of 1 search result", search)
        self.assertIn("resets at midnight", search)
        self.assertNotIn("renewing your current plan", search)
        self.assert_payment_link_for(search)

        checker = SimpleNamespace(check=AsyncMock(return_value="A history report"))
        self.service.vin_checker = checker
        _, vin = await self.service.respond(telegram_update(14, "/vin 1VXBR12EXCP901214"))
        self.assertIn("no VIN checks remaining", vin)
        self.assert_payment_link_for(vin)
        checker.check.assert_not_awaited()

    async def test_paid_plans_have_separate_vin_usage_and_share_the_same_link_flow(self):
        self.accounts.set_plan(42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=2))
        for index in range(5):
            self.assertTrue(self.accounts.reserve_result(42, f"used-search-{index}"))
            self.accounts.finish_result(f"used-search-{index}", delivered=True)
        self.service.vin_checker = SimpleNamespace(check=AsyncMock(return_value="A history report"))
        _, denied = await self.service.respond(telegram_update(15, "Find a Toyota Camry in Lagos"))
        self.assertIn("daily limit", denied)
        self.assertIn("resets at midnight", denied)
        self.assert_payment_link_for(denied)
        _, denied = await self.service.respond(telegram_update(16, "/vin 1VXBR12EXCP901214"))
        self.assertIn("no VIN checks remaining", denied)
        self.assertNotIn("midnight", denied)
        self.assert_payment_link_for(denied)
        self.service.vin_checker.check.assert_not_awaited()

    async def test_paid_only_schedule_requests_offer_payment_link(self):
        for number, text in ((21, "/schedule 07:00 | Find a GLE 450 in Lagos"),
                             (22, "Find a GLE 450 every day at 7am")):
            _, denied = await self.service.respond(telegram_update(number, text))
            self.assertIn("scheduled searches", denied)
            self.assert_payment_link_for(denied)

    async def test_unavailable_stars_offers_payment_link(self):
        _, message = await self.service.respond(telegram_update(24, "/stars"))
        self.assertNotIn("Stars", message)
        self.assert_payment_link_for(message)

    async def test_website_support_and_quota_offer_payment_in_the_current_chat(self):
        _, website_id = self.store.sign_in_verified("olu@example.com")
        self.accounts.mark_verified_email(website_id, "olu@example.com", channel="website")
        self.assertTrue(self.accounts.reserve_result(42, "already-used"))
        self.accounts.finish_result("already-used", delivered=True)
        self.service.vin_checker = SimpleNamespace(check=AsyncMock(return_value="A history report"))
        for number, text in ((17, "/plans"), (18, "Find a Toyota Camry in Lagos"),
                             (19, "/vin 1VXBR12EXCP901214"), (23, "/schedule 07:00 | Find a GLE in Lagos")):
            update = {**telegram_update(number, text, website_id), "_channel": "website"}
            _, message = await self.service.respond(update)
            self.assertIn("with /pay", message)
            self.assertNotIn("/chat#pay=", message)

    async def test_support_message_is_kept_when_payment_link_is_unavailable(self):
        with patch.object(self.store, "issue_payment_handoff", side_effect=RuntimeError("database error")):
            _, message = await self.service.respond(telegram_update(20, "/paysupport Please check my transfer"))
        self.assertIn("sent to the administrator", message)
        self.assertEqual(self.management.messages(42)[0]["body"], "Please check my transfer")

    def test_tokens_are_hashed_single_use_and_expire(self):
        token = self.store.issue_payment_handoff(42)
        with self.db.transaction() as q:
            row = q.execute("SELECT * FROM website_payment_handoffs").fetchone()
        self.assertEqual(row["token_hash"], token_hash(token))
        self.assertNotEqual(row["token_hash"], token)
        self.assertEqual(self.store.consume_payment_handoff(token)["telegram_user_id"], 42)
        with self.assertRaisesRegex(ValueError, "invalid or expired"):
            self.store.consume_payment_handoff(token)
        expired = self.store.issue_payment_handoff(42)
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE website_payment_handoffs SET expires_at=? WHERE token_hash=?",
                      ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), token_hash(expired)))
        with self.assertRaisesRegex(ValueError, "invalid or expired"):
            self.store.consume_payment_handoff(expired)
        for invalid in ("", "x" * 43, None, "x" * 500):
            with self.assertRaisesRegex(ValueError, "invalid or expired"):
                self.store.consume_payment_handoff(invalid)

    def test_concurrent_redemption_succeeds_only_once(self):
        token = self.store.issue_payment_handoff(42)
        def redeem(_):
            try:
                self.store.consume_payment_handoff(token)
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=5) as pool:
            self.assertEqual(sum(pool.map(redeem, range(5))), 1)

    def test_changed_email_or_block_invalidates_a_pending_link(self):
        token = self.store.issue_payment_handoff(42)
        self.accounts.mark_verified_email(42, "new@example.com", channel="telegram")
        with self.assertRaisesRegex(ValueError, "invalid or expired"):
            self.store.consume_payment_handoff(token)
        token = self.store.issue_payment_handoff(42)
        self.accounts.set_blocked(42, True)
        with self.assertRaisesRegex(ValueError, "blocked"):
            self.store.consume_payment_handoff(token)

    def test_public_url_must_be_a_safe_origin(self):
        self.assertEqual(website_public_origin("https://nextline.chat/"), "https://nextline.chat")
        self.assertEqual(website_public_origin("http://localhost:8000"), "http://localhost:8000")
        for value in ("http://nextline.chat", "https://user@nextline.chat", "https://nextline.chat/chat",
                      "https://nextline.chat?x=y", "javascript:alert(1)", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                website_public_origin(value)


class HandoffHTTPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "web.db"
        self.db = Database(self.path)
        self.codes = []
        otp = EmailOTP(self.db, "test-otp-secret-" * 4, sender=lambda email, code: self.codes.append((email, code)))
        self.app = WebsiteApplication(self.db, secure_cookie=True, otp=otp)
        self.management = Management(self.db)
        self.cookie = self.csrf = ""
        self.app.accounts.get_or_create(42, 42)
        self.app.accounts.save_name(42, "Olu")
        self.app.accounts.save_email(42, "olu@example.com")
        self.app.accounts.mark_verified_email(42, "olu@example.com", channel="telegram")
        self.service = ConversationService(object(), accounts=self.app.accounts, management=self.management,
                                           otp=otp, website_store=self.app.store)

    def tearDown(self):
        self.temp.cleanup()

    def request(self, method, path, data=None, *, cookie=None, csrf=None, signature=None):
        handler = WebsiteHandler.__new__(WebsiteHandler)
        handler.server = SimpleNamespace(application=self.app)
        handler.command, handler.path, handler.request_version = method, path, "HTTP/1.1"
        handler.requestline, handler.client_address = f"{method} {path} HTTP/1.1", ("127.0.0.1", 12345)
        handler.headers = Message()
        handler.headers["Cookie"] = self.cookie if cookie is None else cookie
        handler.headers["X-CSRF-Token"] = self.csrf if csrf is None else csrf
        payload = data if isinstance(data, bytes) else json.dumps(data).encode() if data is not None else b""
        for name, value in (signature or {}).items():
            handler.headers[name] = value
        if data is not None:
            handler.headers["Content-Type"] = "application/json"
            handler.headers["Content-Length"] = str(len(payload))
        handler.rfile, handler.wfile = BytesIO(payload), BytesIO()
        (handler.do_GET if method == "GET" else handler.do_POST)()
        head, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
        lines = head.decode().split("\r\n")
        status = int(lines[0].split()[1])
        headers = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
        return status, headers, json.loads(body)

    @patch("car_finder.login_attempts.time", return_value=1000.25)
    def test_email_lock_persists_across_resends_sessions_and_payment_links(self, clock):
        email = "olu@example.com"
        token, user_id = self.app.store.sign_in_verified(email)
        self.app.accounts.mark_verified_email(user_id, email, channel="website")
        handoff = self.app.store.issue_payment_handoff(42)
        start = "/api/auth/start"
        verify = "/api/auth/verify"
        with patch("car_finder.email_otp.datetime", wraps=datetime) as otp_clock:
            otp_clock.now.return_value = datetime.now(timezone.utc)
            _, _, body = self.request("POST", start, {"email": email})
            challenge = body["challenge"]
            wrong = {"challenge": challenge, "code": "incorrect"}
            self.assertEqual(self.request("POST", verify, wrong)[0], 400)
            self.assertEqual(self.request("POST", verify, wrong)[0], 400)
            status, headers, body = self.request("POST", verify, wrong)
            self.assertEqual((status, headers["Retry-After"]), (429, "300"))
            self.assertIn("2 more failed attempts will permanently lock", body["error"])
            self.assertEqual(self.request("POST", verify, {"challenge": challenge, "code": self.codes[-1][1]})[0], 429)
            self.assertEqual(self.request("POST", start, {"email": email.upper()})[0], 429)
            self.assertEqual(len(self.codes), 1)
            self.assertEqual(self.request("POST", "/api/auth/handoff", {"token": handoff})[0], 429)
            clock.return_value += 300
            otp_clock.now.return_value += timedelta(minutes=5)
            status, _, body = self.request("POST", start, {"email": email.upper()})
            self.assertEqual(status, 200)
            self.assertIn("2 more failed attempts", body["warning"])
            fresh = body["challenge"]
            status, _, body = self.request("POST", verify, {"challenge": fresh, "code": "incorrect"})
            self.assertEqual(status, 400)
            self.assertIn("One more failed attempt will permanently lock", body["error"])
            otp_clock.now.return_value += timedelta(seconds=61)
            status, _, body = self.request("POST", start, {"email": email})
            self.assertEqual(status, 200)
            self.assertIn("One more failed attempt", body["warning"])
            fresh = body["challenge"]
            status, headers, body = self.request("POST", verify, wrong)
            self.assertEqual(status, 423)
            self.assertIn("permanently locked", body["error"])
            self.assertNotIn("Set-Cookie", headers)
        clock.return_value += 365 * 86400
        self.assertEqual(self.request("POST", start, {"email": email})[0], 423)
        self.assertEqual(self.request("POST", verify, {"challenge": fresh, "code": self.codes[-1][1]})[0], 423)
        self.assertEqual(self.request("POST", "/api/auth/handoff", {"token": handoff})[0], 423)
        self.assertFalse(self.request("GET", "/api/session", cookie="wesabicars_chat=" + token)[2]["authenticated"])
        with self.assertRaisesRegex(ValueError, "permanently locked"):
            self.app.accounts.mark_verified_email(42, "renamed@example.com", channel="telegram")
        self.assertEqual(self.request("POST", start, {"email": "different@example.com"})[0], 200)

    async def test_payment_handoff_asks_for_a_missing_name_and_saves_it(self):
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE customers SET full_name=NULL WHERE user_id=?", (42,))
        handoff = self.app.store.issue_payment_handoff(42)
        status, headers, result = self.request("POST", "/api/auth/handoff", {"token": handoff})
        self.assertEqual(status, 200)
        self.assertTrue(result["name_required"])
        self.cookie, self.csrf = headers["Set-Cookie"].split(";", 1)[0], result["csrf"]
        self.assertTrue(self.request("GET", "/api/session")[2]["name_required"])
        self.assertEqual(self.request("POST", "/api/profile/name", {"name": "Olu Akintayo"})[0], 200)
        self.assertEqual(self.app.accounts.get(42).full_name, "Olu Akintayo")
        self.assertFalse(self.request("GET", "/api/session")[2]["name_required"])

    async def test_telegram_sign_in_opens_website_checkout_and_verified_renewal_is_shared(self):
        self.app.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=10))
        _, reply = await self.service.respond(telegram_update(1, "/pay"))
        token = next(part for part in reply.split() if part.startswith("https://")).split("#pay=", 1)[1]
        status, headers, body = self.request("POST", "/api/auth/handoff", {"token": token})
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("Secure", headers["Set-Cookie"])
        self.assertTrue(body["linked"])
        self.assertEqual(self.codes, [], "The handoff must not require another email code")
        self.cookie, self.csrf = headers["Set-Cookie"].split(";", 1)[0], body["csrf"]
        session = self.app.store.session(self.cookie.split("=", 1)[1])
        website_id = session["user_id"]
        self.assertLess(website_id, 0)
        self.assertEqual(self.app.accounts.linked_account(website_id), 42)
        self.assertEqual(self.app.accounts.get(website_id).plan.code, "tier2_monthly")
        self.assertEqual(self.request("GET", "/api/session")[2]["plan"], "Tier 2 monthly")
        self.assertTrue(body["open_plans"])
        self.assertEqual(self.request("GET", "/api/messages")[2]["messages"], [])
        self.assertEqual(self.request("POST", "/api/auth/handoff", {"token": token})[0], 400)
        provider = Provider(self.app.accounts, app=self.app)
        quote_path = "/api/checkout/quote"
        buy = {"code":"tier1_weekly","amount":"0.01","product_id":"fake","user_id":99}
        self.assertEqual(self.request("POST", quote_path, buy, cookie="")[0], 401)
        self.assertEqual(self.request("POST", quote_path, buy, csrf="bad")[0], 403)
        status, _, quote = self.request("POST", quote_path, buy)
        self.assertEqual(status, 200)
        self.assertEqual(quote["amount"], "5.00")
        self.assertEqual(quote["kind"], "queued")
        order_id = {"reference":quote["reference"]}
        self.assertEqual(self.request("POST", "/api/checkout", order_id, csrf="bad")[0], 403)
        status, _, order = self.request("POST", "/api/checkout", order_id)
        self.assertEqual(status, 200)
        url = "/api/orders/" + quote["reference"]
        self.assertEqual(self.request("GET", url)[2]["status"], "pending")
        self.assertFalse(self.app.accounts.upcoming_periods(42))
        hook = "/api/bachs/webhook"
        raw, signature = provider.signed(order)
        self.assertEqual(self.request("POST", hook, raw, cookie="", signature={})[0], 400)
        self.assertEqual(self.request("POST", hook, raw + b" ", cookie="", signature=signature)[0], 400)
        self.assertEqual(self.request("POST", hook, raw, cookie="", signature=signature)[0], 503)
        provider.complete(order)
        for _ in range(2):
            self.assertEqual(self.request("POST", hook, raw, cookie="", signature=signature)[0], 200)
        self.assertEqual(self.request("GET", url)[2]["status"], "paid")
        history = self.request("GET", "/api/orders")[2]
        self.assertEqual(history["orders"][0]["status"], "paid")
        self.assertNotIn("url", history["orders"][0])
        self.assertEqual(history["plan"], "Tier 2 monthly")
        self.assertEqual(self.app.accounts.get(website_id).plan.code, "tier2_monthly")
        upcoming = self.app.accounts.upcoming_periods(42)
        self.assertEqual([period["plan_code"] for period in upcoming], ["tier1_weekly"])
        self.assertEqual(self.app.accounts.get(42, upcoming[0]["starts_at"]).plan.code, "tier1_weekly")
        self.assertEqual(self.management.messages(42), [])

    async def test_different_signed_in_account_does_not_consume_or_replace_the_link(self):
        browser_token, other = self.app.store.sign_in_verified("other@example.com")
        self.app.accounts.mark_verified_email(other, "other@example.com", channel="website")
        self.cookie = "wesabicars_chat=" + browser_token
        handoff = self.app.store.issue_payment_handoff(42)
        status, headers, body = self.request("POST", "/api/auth/handoff", {"token": handoff})
        self.assertEqual(status, 409)
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn("another account", body["error"])
        self.assertEqual(self.app.store.session(browser_token)["user_id"], other)
        status, _, body = self.request("POST", "/api/auth/handoff", {"token": handoff}, cookie="")
        self.assertEqual(status, 200)
        self.assertTrue(body["linked"])

    async def test_conflicting_paid_accounts_are_not_merged(self):
        _, web = self.app.store.sign_in_verified("olu@example.com")
        self.app.accounts.mark_verified_email(web, "olu@example.com", channel="website")
        # Remove the automatic free-account link so both independent paid plans can be tested.
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM customer_identity_links WHERE website_user_id=?", (web,))
        self.app.accounts.set_plan(web, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=5))
        self.app.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=5))
        handoff = self.app.store.issue_payment_handoff(42)
        status, headers, body = self.request("POST", "/api/auth/handoff", {"token": handoff})
        self.assertEqual(status, 400)
        self.assertIn("Both accounts have active paid plans", body["error"])
        self.assertNotIn("Set-Cookie", headers)
        self.assertIsNone(self.app.accounts.linked_account(web))
        self.assertEqual(self.app.accounts.get(web).plan.code, "tier1_weekly")
        self.assertEqual(self.app.accounts.get(42).plan.code, "tier2_monthly")

    async def test_email_changed_during_redemption_is_not_reverted(self):
        handoff = self.app.store.issue_payment_handoff(42)
        consume = self.app.store.consume_payment_handoff

        def change_email(*args, **kwargs):
            proof = consume(*args, **kwargs)
            self.app.accounts.mark_verified_email(42, "new@example.com", channel="telegram")
            return proof

        with patch.object(self.app.store, "consume_payment_handoff", side_effect=change_email):
            status, headers, body = self.request("POST", "/api/auth/handoff", {"token": handoff})
        self.assertEqual(status, 400)
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn("account changed", body["error"])
        self.assertEqual(self.app.accounts.get(42).email, "new@example.com")
        self.assertTrue(self.app.accounts.email_verified(42, "new@example.com"))

    async def test_handoff_does_not_depend_on_chat_workers(self):
        handoff = self.app.store.issue_payment_handoff(42)
        with patch.object(self.app.store, "enqueue", side_effect=AssertionError("unexpected job")):
            status, _, body = self.request("POST", "/api/auth/handoff", {"token": handoff})
        self.assertEqual(status, 200)
        self.assertTrue(body["open_plans"])

    async def test_unconfigured_checkout_is_disabled(self):
        handoff = self.app.store.issue_payment_handoff(42)
        status, headers, result = self.request("POST", "/api/auth/handoff", {"token": handoff})
        self.cookie, self.csrf = headers["Set-Cookie"].split(";", 1)[0], result["csrf"]
        self.assertEqual(self.request("POST", "/api/checkout/quote", {"code":"tier1_weekly"})[0], 503)
        self.assertEqual(self.management.payments(), [])


if __name__ == "__main__":
    unittest.main()

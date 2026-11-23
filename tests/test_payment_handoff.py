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
        self.management.save_payment_configuration({"ngn_bank": "Example Bank account 123"})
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

        self.management.save_payment_configuration({"payment_method": "stars"})
        _, message = await self.service.respond(telegram_update(4, "/pay"))
        self.assertIn("/chat#pay=", message)
        self.assertIn("/stars", message)
        _, options = await self.service.respond(telegram_update(5, "/stars"))
        self.assertIn("/stars_tier2_monthly", options)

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

    async def test_paysupport_offers_the_link_and_still_sends_support_messages(self):
        _, help_text = await self.service.respond(telegram_update(11, "/paysupport"))
        self.assertIn("send /paysupport followed by your question", help_text)
        self.assert_payment_link_for(help_text)
        self.assertEqual(self.management.messages(42), [])

        _, confirmation = await self.service.respond(telegram_update(12, "/paysupport My transfer is missing"))
        self.assertIn("sent to the administrator", confirmation)
        self.assertEqual(self.management.messages(42)[0]["body"], "My transfer is missing")
        self.assert_payment_link_for(confirmation)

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
        self.assertIn("VIN checks are available on paid plans", vin)
        self.assert_payment_link_for(vin)
        checker.check.assert_not_awaited()

    async def test_paid_limits_offer_link_and_explain_search_and_vin_renewal(self):
        self.accounts.set_plan(42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=2))
        for index in range(5):
            self.assertTrue(self.accounts.reserve_result(42, f"used-search-{index}"))
            self.accounts.finish_result(f"used-search-{index}", delivered=True)
        for index in range(7):
            self.assertTrue(self.accounts.reserve_vin(42, f"used-vin-{index}"))
            self.accounts.finish_vin(f"used-vin-{index}", delivered=True)
        self.service.vin_checker = SimpleNamespace(check=AsyncMock(return_value="A history report"))
        _, denied = await self.service.respond(telegram_update(15, "Find a Toyota Camry in Lagos"))
        self.assertIn("daily limit", denied)
        self.assertIn("resets at midnight", denied)
        self.assertIn("does not reset today's usage", denied)
        self.assert_payment_link_for(denied)
        _, denied = await self.service.respond(telegram_update(16, "/vin 1VXBR12EXCP901214"))
        self.assertIn("allowance of 7 VIN checks", denied)
        self.assertIn("same-plan renewal starts after your paid subscription ends", denied)
        self.assertNotIn("midnight", denied)
        self.assert_payment_link_for(denied)
        self.service.vin_checker.check.assert_not_awaited()

    async def test_paid_only_schedule_requests_offer_payment_link(self):
        for number, text in ((21, "/schedule 07:00 | Find a GLE 450 in Lagos"),
                             (22, "Find a GLE 450 every day at 7am")):
            _, denied = await self.service.respond(telegram_update(number, text))
            self.assertIn("Tier 2 and Tier 3", denied)
            self.assert_payment_link_for(denied)

    async def test_unavailable_stars_offers_payment_link(self):
        _, message = await self.service.respond(telegram_update(24, "/stars"))
        self.assertIn("Stars are not currently available", message)
        self.assert_payment_link_for(message)

    async def test_website_support_and_quota_offer_payment_in_the_current_chat(self):
        _, website_id = self.store.sign_in_verified("olu@example.com")
        self.accounts.mark_verified_email(website_id, "olu@example.com", channel="website")
        self.assertTrue(self.accounts.reserve_result(42, "already-used"))
        self.accounts.finish_result("already-used", delivered=True)
        self.service.vin_checker = SimpleNamespace(check=AsyncMock(return_value="A history report"))
        for number, text in ((17, "/paysupport"), (18, "Find a Toyota Camry in Lagos"),
                             (19, "/vin 1VXBR12EXCP901214"), (23, "/schedule 07:00 | Find a GLE in Lagos")):
            update = {**telegram_update(number, text, website_id), "_channel": "website"}
            _, message = await self.service.respond(update)
            self.assertIn("Open your payment options: /pay", message)
            self.assertNotIn("/chat#pay=", message)

    async def test_support_message_is_kept_when_payment_link_is_unavailable(self):
        with patch.object(self.store, "issue_payment_handoff", side_effect=RuntimeError("database error")):
            with self.assertLogs("car_finder.service", level="WARNING"):
                _, message = await self.service.respond(telegram_update(20, "/paysupport Please check my transfer"))
        self.assertIn("sent to the administrator", message)
        self.assertIn("payment page is temporarily unavailable", message)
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
        self.management.save_payment_configuration({"ngn_bank": "Example Bank account 123"})
        self.cookie = self.csrf = ""
        self.app.accounts.get_or_create(42, 42)
        self.app.accounts.save_name(42, "Olu")
        self.app.accounts.save_email(42, "olu@example.com")
        self.app.accounts.mark_verified_email(42, "olu@example.com", channel="telegram")
        self.service = ConversationService(object(), accounts=self.app.accounts, management=self.management,
                                           otp=otp, website_store=self.app.store)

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
        return status, headers, json.loads(body)

    async def test_telegram_link_signs_in_queues_pay_and_preserves_subscription(self):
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
        self.assertEqual(self.request("GET", "/api/messages")[2]["messages"][0]["text"], "/pay")
        self.assertEqual(self.request("POST", "/api/auth/handoff", {"token": token})[0], 400)

        inbox = Inbox(self.path)
        task = asyncio.create_task(worker(inbox, self.service, NoTelegram(), self.app.store))
        try:
            async with asyncio.timeout(5):
                while len(self.app.store.messages(website_id)[0]) < 2:
                    await asyncio.sleep(.03)
            menu = self.app.store.messages(website_id)[0][-1]["text"]
            self.assertIn("/pay_tier1_weekly_ngn — ₦25,000\n5 search results per day and 7 VIN checks per payment", menu)
            self.assertIn("/pay_tier2_monthly_ngn — ₦250,000\n10 search results per day and 150 VIN checks per payment", menu)
            status, _, _ = self.request("POST", "/api/messages", {"text": "/pay_tier1_weekly_ngn",
                                                                      "message_id": str(uuid.uuid4())})
            self.assertEqual(status, 202)
            async with asyncio.timeout(5):
                while len(self.app.store.messages(website_id)[0]) < 4:
                    await asyncio.sleep(.03)
            payment = self.management.payments()[0]
            self.assertEqual(payment["user_id"], website_id)
            self.assertIn(payment["reference"], self.app.store.messages(website_id)[0][-1]["text"])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            inbox.close()
        self.management.report_payment(website_id, payment["reference"], 25000)
        sent = []
        admin = AdminApplication(self.db, "owner", "long-test-password", sender=lambda token, chat, text: sent.append((chat, text)))
        self.assertTrue(admin.review_payment(payment["reference"], approve=True))
        self.assertEqual(self.app.accounts.get(42).plan.code, "tier1_weekly")
        self.assertEqual(self.app.accounts.get(website_id).plan.code, "tier1_weekly")
        self.assertEqual(sent[0][0], 42)
        self.assertIn(payment["reference"], sent[0][1])
        self.assertIn(payment["reference"], self.app.store.messages(website_id)[0][-1]["text"])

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

    async def test_queue_failure_still_signs_in_with_an_actionable_message(self):
        handoff = self.app.store.issue_payment_handoff(42)
        with patch.object(self.app.store, "enqueue", side_effect=RuntimeError("queue unavailable")):
            with self.assertLogs("car_finder.website", level="WARNING"):
                status, headers, body = self.request("POST", "/api/auth/handoff", {"token": handoff})
        self.assertEqual(status, 200)
        self.assertIn("Send /pay", body["notice"])
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertTrue(self.request("GET", "/api/session")[2]["authenticated"])

    async def test_failed_telegram_notification_does_not_hide_website_delivery(self):
        handoff = self.app.store.issue_payment_handoff(42)
        status, headers, _ = self.request("POST", "/api/auth/handoff", {"token": handoff})
        self.assertEqual(status, 200)
        website_token = headers["Set-Cookie"].split(";", 1)[0].split("=", 1)[1]
        website_id = self.app.store.session(website_token)["user_id"]
        payment = self.management.create_payment(website_id, "tier1_weekly", "NGN", "website:test", channel="website")
        self.management.report_payment(website_id, payment["reference"], 25000)

        def fail_telegram(*_):
            raise TelegramError("sendMessage", 403)

        admin = AdminApplication(self.db, "owner", "long-test-password", sender=fail_telegram)
        with self.assertLogs("car_finder.admin_web", level="WARNING"):
            self.assertFalse(admin.review_payment(payment["reference"], approve=False))
        messages = self.app.store.messages(website_id)[0]
        self.assertIn("was rejected", messages[-1]["text"])
        self.assertEqual(self.management.messages(42)[0]["status"], "failed")
        self.assertEqual(self.management.payments()[0]["status"], "rejected")


if __name__ == "__main__":
    unittest.main()

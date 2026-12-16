from payment_fixtures import Provider, seed_legacy
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import uuid

from car_finder.accounts import Accounts
from car_finder.analytics import Analytics, RunUsage
from car_finder.agent import AgentReply
from car_finder.database import Database
from car_finder.email_otp import EmailOTP, EmailUnavailable, cloudflare_sender
from car_finder.login_attempts import LoginDenied
from car_finder.management import Management
from car_finder.plans import PLANS, plan_expiry
from car_finder.schedules import Schedules
from car_finder.service import ConversationService, worker
from car_finder.storage import Inbox
from car_finder.website_store import WebsiteStore


class Finder:
    model = "test"

    async def run(self, chat, user, text, *, session_key=None):
        return AgentReply("Found 5 Toyotas", "results", 5, RunUsage(10, 0, 0, 2))

    async def reset(self, chat, user):
        pass


class NoTelegram:
    async def typing(self, chat):
        raise AssertionError("Website delivery must not use Telegram")

    async def send_message(self, chat, text):
        raise AssertionError("Website delivery must not use Telegram")


class EmailOTPTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "test.db"
        self.db = Database(self.path)
        self.accounts = Accounts(self.db)
        self.store = WebsiteStore(self.db)
        self.inbox = Inbox(self.path)
        self.analytics = Analytics(self.db)
        self.management = Management(self.db)
        self.schedules = Schedules(self.db, require_verified_email=True)
        self.sent = []
        self.otp = EmailOTP(self.db, "test-secret-" * 5, sender=lambda email, code: self.sent.append((email, code)))
        self.service = ConversationService(Finder(), accounts=self.accounts, analytics=self.analytics,
                                           schedules=self.schedules, management=self.management, otp=self.otp)

    def tearDown(self):
        self.inbox.close()
        self.temp.cleanup()

    def telegram(self, number, text, user_id=42):
        return {"update_id": number, "message": {"chat": {"id": user_id, "type": "private"},
                                                   "from": {"id": user_id}, "text": text}}

    def website_sign_in(self, email="olu@example.com"):
        challenge = self.otp.issue("website", email, name="Olu")
        proof = self.otp.verify(challenge, self.sent[-1][1], purpose="website")
        token, website_id = self.store.sign_in_verified(proof["email_key"], proof["display_name"] or "")
        note = self.accounts.mark_verified_email(website_id, proof["email_key"], channel="website")
        return token, website_id, note

    async def verify_telegram(self, user_id=42):
        _, prompt = await self.service.respond(self.telegram(10, "/profile", user_id))
        self.assertIn("six-digit", prompt)
        code = self.sent[-1][1]
        _, result = await self.service.respond(self.telegram(11, code, user_id))
        self.assertIn("Email verified", result)
        return result

    async def test_existing_paid_telegram_account_links_after_both_channels_verify(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        expiry = datetime.now(timezone.utc) + timedelta(days=20)
        seed_legacy(self.accounts, 42, "tier2_monthly", expiry)
        await self.verify_telegram()
        token, web, note = self.website_sign_in("OLU@example.com")
        self.assertIsNone(note)
        self.assertEqual(self.store.session(token)["user_id"], web)
        self.assertEqual(self.accounts.linked_account(web), 42)
        self.assertEqual(self.accounts.get(web).plan.code, "tier2_monthly")
        self.assertEqual(self.accounts.get(web).plan_expires_at, expiry)
        self.assertTrue(self.accounts.reserve_result(42, "telegram:one"))
        self.accounts.finish_result("telegram:one", delivered=True)
        self.assertTrue(self.accounts.reserve_vin(web, "website:vin"))
        self.accounts.finish_vin("website:vin", delivered=True)
        self.assertEqual(self.accounts.used_today(web), 1)
        self.assertEqual(self.accounts.vin_used_today(42), 1)
        users = {row["user_id"]: row for row in self.management.dashboard()["users"]}
        self.assertEqual(users[web]["active_plan"], "Tier 2 monthly")
        self.assertEqual(users[web]["linked_user_id"], 42)
        self.assertEqual(users[42]["linked_user_id"], web)
        self.accounts.set_blocked(web, True)
        self.assertTrue(self.accounts.is_blocked(42))
        self.accounts.set_blocked(42, False)
        self.assertFalse(self.accounts.is_blocked(web))

    async def test_unverified_existing_telegram_email_does_not_transfer_paid_access(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        self.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=20))
        _, web, _ = self.website_sign_in()
        self.assertIsNone(self.accounts.linked_account(web))
        self.assertEqual(self.accounts.get(web).plan.code, "free")
        self.assertTrue(self.accounts.reserve_result(web, "website:before-link"))
        self.accounts.finish_result("website:before-link", delivered=True)
        result = await self.verify_telegram()
        self.assertIn("share your subscription", result)
        self.assertEqual(self.accounts.get(web).plan.code, "tier2_monthly")
        self.assertEqual(self.accounts.used_today(42), 1)

    async def test_existing_paid_website_plan_survives_linking_to_free_telegram(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        _, web, _ = self.website_sign_in()
        expiry = datetime.now(timezone.utc) + timedelta(days=14)
        seed_legacy(self.accounts, web, "tier2_monthly", expiry)
        self.assertTrue(self.accounts.reserve_vin(web, "website-before-link"))
        self.accounts.finish_vin("website-before-link", delivered=True)
        renewed_expiry = plan_expiry(PLANS["tier2_monthly"], expiry)
        seed_legacy(self.accounts, web, "tier2_monthly", renewed_expiry)
        await self.verify_telegram()
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")
        self.assertEqual(self.accounts.get(web).plan_expires_at, renewed_expiry)
        self.assertEqual(self.accounts.vin_used_in_allowance(42), 1)
        self.assertEqual(self.accounts.vin_used_in_allowance(web), 1)
        self.assertTrue(self.accounts.reserve_vin(42, "telegram-after-link"))
        self.assertEqual(self.accounts.vin_used_in_allowance(web), 2)
        self.assertEqual(self.accounts.vin_allowance_status(42), (2, expiry))
        self.assertEqual(self.accounts.vin_allowance_status(web, expiry), (0, renewed_expiry))

    async def test_linked_website_schedule_uses_shared_plan_and_website_delivery(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        due = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0) + timedelta(days=1)
        self.accounts.set_plan(42, "tier2_monthly", due + timedelta(days=1))
        await self.verify_telegram()
        _, web, _ = self.website_sign_in()
        self.schedules.add(web, web, "07:00", "Find a Toyota in Lagos", now=due - timedelta(days=1))
        self.assertEqual(self.schedules.enqueue_due(due), 1)
        task = asyncio.create_task(worker(self.inbox, self.service, NoTelegram(), self.store))
        try:
            async with asyncio.timeout(5):
                while not self.store.messages(web)[0]:
                    await asyncio.sleep(.03)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertIn("Scheduled search", self.store.messages(web)[0][0]["text"])

    async def test_new_telegram_registration_requires_email_code(self):
        self.assertIn("name", (await self.service.respond(self.telegram(1, "/start")))[1].lower())
        await self.service.respond(self.telegram(2, "Olu"))
        _, prompt = await self.service.respond(self.telegram(3, "olu@example.com"))
        self.assertIn("six-digit", prompt)
        self.assertFalse(self.accounts.email_verified(42, "olu@example.com"))
        self.assertIn("Incorrect", (await self.service.respond(self.telegram(4, "000000x")))[1])
        _, result = await self.service.respond(self.telegram(5, self.sent[-1][1]))
        self.assertIn("Email verified", result)
        self.assertTrue(self.accounts.email_verified(42, "olu@example.com"))

    async def test_verified_email_change_keeps_linked_sign_in_in_sync(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        await self.verify_telegram()
        _, web, _ = self.website_sign_in()
        await self.service.respond(self.telegram(30, "/editprofile"))
        await self.service.respond(self.telegram(31, "/skip"))
        self.assertEqual(self.accounts.get(42).full_name, "Olu")
        self.assertIn("six-digit", (await self.service.respond(self.telegram(32, "new@example.com")))[1])
        self.assertEqual(self.accounts.get(web).email, "olu@example.com")
        await self.service.respond(self.telegram(33, self.sent[-1][1]))
        self.assertEqual(self.accounts.get(web).email, "new@example.com")
        self.assertTrue(self.accounts.email_verified(web, "new@example.com"))
        token, same_web, _ = self.website_sign_in("new@example.com")
        self.assertEqual(same_web, web)
        self.assertEqual(self.store.session(token)["email"], "new@example.com")

    async def test_email_change_requested_on_website_is_verified_and_shared(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        await self.verify_telegram()
        _, web, _ = self.website_sign_in()
        def update(number, text):
            return {"update_id": number, "_channel": "website", "message": {
                "chat": {"id": web, "type": "private"}, "from": {"id": web}, "text": text}}
        await self.service.respond(update(70, "/editprofile"))
        await self.service.respond(update(71, "/skip"))
        self.assertEqual(self.accounts.get(web).full_name, "Olu")
        self.assertIn("six-digit", (await self.service.respond(update(72, "new@example.com")))[1])
        self.assertEqual(self.accounts.get(42).email, "olu@example.com")
        await self.service.respond(update(73, self.sent[-1][1]))
        self.assertEqual(self.accounts.get(42).email, "new@example.com")
        self.assertTrue(self.accounts.email_verified(42, "new@example.com"))

    async def test_website_payment_and_delivery_share_the_telegram_allowance(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        await self.verify_telegram()
        _, web, _ = self.website_sign_in()
        Provider(self.accounts).pay(web, "tier1_monthly")
        self.assertEqual(self.accounts.get(42).plan.code, "tier1_monthly")
        self.store.enqueue(web, "Find a Toyota in Lagos", str(uuid.uuid4()))
        task = asyncio.create_task(worker(self.inbox, self.service, NoTelegram(), self.store))
        try:
            async with asyncio.timeout(5):
                while len(self.store.messages(web)[0]) < 2:
                    await asyncio.sleep(.03)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(self.accounts.used_today(42), 1)
        self.assertEqual(self.accounts.used_today(web), 1)
        self.assertEqual(self.analytics.report()["input_tokens"], 10)
        self.analytics.record(42, "telegram:usage", "test", "results", RunUsage(2, 0, 0, 1))
        report = self.analytics.report()
        self.assertEqual(report["users"], 1)
        self.assertEqual(report["registered_accounts"], 1)
        self.assertEqual(report["active_plans"]["tier1_monthly"], 1)

    async def test_parallel_requests_share_one_free_allowance(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        await self.verify_telegram()
        _, web, _ = self.website_sign_in()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda index: self.accounts.reserve_result(
                42 if index % 2 else web, f"request:{index}"), range(12)))
        self.assertEqual(sum(results), 1)

    async def test_both_paid_plans_are_not_silently_merged(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        expiry = datetime.now(timezone.utc) + timedelta(days=20)
        seed_legacy(self.accounts, 42, "tier2_monthly", expiry)
        token, web, _ = self.website_sign_in()
        self.accounts.set_plan(web, "tier1_monthly", expiry)
        result = await self.verify_telegram()
        self.assertIn("Both accounts have active paid plans", result)
        self.assertIsNone(self.accounts.linked_account(web))
        self.assertEqual(self.accounts.get(web).plan.code, "tier1_monthly")
        self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")

    @patch("car_finder.login_attempts.time", return_value=1000.25)
    def test_simultaneous_code_failures_stop_at_cooldown_and_success_resets_count(self, clock):
        email = "olu@example.com"
        challenge = self.otp.issue("website", email)
        code = self.sent[-1][1]
        wrong = "000000" if code != "000000" else "000001"
        other_worker = EmailOTP(self.db, self.otp.secret, sender=self.otp.sender)

        def attempt(index):
            worker = self.otp if index % 2 else other_worker
            with self.assertRaises(LoginDenied) as denied:
                worker.verify(challenge, wrong, purpose="website")
            return denied.exception.status

        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(attempt, range(6)))
        self.assertCountEqual(statuses, [400, 400, 429, 429, 429, 429])
        with self.assertRaisesRegex(LoginDenied, "5 minutes"):
            other_worker.verify(challenge, code, purpose="website")
        with self.db.transaction() as q:
            self.assertEqual(q.execute("SELECT attempts FROM email_otp_challenges WHERE challenge_id=?",
                                       (challenge,)).fetchone()["attempts"], 3)
        clock.return_value += 300
        self.otp.verify(challenge, code, purpose="website")
        second = self.otp.issue("website", email.upper())
        with self.assertRaisesRegex(ValueError, "expired"):
            self.otp.verify(second, code, purpose="telegram", user_id=99)
        with self.assertRaisesRegex(LoginDenied, "4 more failed attempts"):
            self.otp.verify(second, "not-a-code", purpose="website")

    @patch("car_finder.login_attempts.time", return_value=1000.25)
    def test_changing_an_unverified_telegram_email_keeps_the_account_attempt_count(self, clock):
        self.accounts.get_or_create(42, 42)
        address = "first@example.com"
        first = self.otp.issue("telegram", address, user_id=42)
        for _ in range(2):
            with self.assertRaisesRegex(LoginDenied, "Incorrect code"):
                self.otp.verify(first, "wrong", purpose="telegram", user_id=42)
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE email_otp_challenges SET created_at=? WHERE challenge_id=?",
                      ((datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(), first))
        second, warning = self.otp.issue_with_warning("telegram", "second@example.com", user_id=42)
        self.assertIn("3 more failed attempts", warning)
        with self.assertRaisesRegex(LoginDenied, "5 minutes"):
            self.otp.verify(second, "wrong", purpose="telegram", user_id=42)
        clock.return_value += 300
        for message in ("One more failed attempt", "permanently locked"):
            with self.assertRaisesRegex(LoginDenied, message):
                self.otp.verify(second, "wrong", purpose="telegram", user_id=42)
        with self.assertRaisesRegex(LoginDenied, "permanently locked"):
            self.otp.issue("telegram", "third@example.com", user_id=42)
        # An unverified Telegram user cannot spend another customer's attempts.
        web, warning = self.otp.issue_with_warning("website", address)
        self.assertIsNone(warning)
        self.otp.verify(web, self.sent[-1][1], purpose="website")

    def test_exhausted_legacy_challenge_expiry_and_one_time_use(self):
        challenge = self.otp.issue("website", "olu@example.com")
        code = self.sent[-1][1]
        # A challenge exhausted before account-level limits were introduced.
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE email_otp_challenges SET attempts=5 WHERE challenge_id=?", (challenge,))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.otp.verify(challenge, code, purpose="website")
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE email_otp_challenges SET created_at=? WHERE challenge_id=?",
                      ((datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat(), challenge))
        second = self.otp.issue("website", "olu@example.com")
        code = self.sent[-1][1]
        with self.assertRaisesRegex(ValueError, "expired"):
            self.otp.verify(second, code, purpose="telegram", user_id=42)
        self.otp.verify(second, code, purpose="website")
        with self.assertRaisesRegex(ValueError, "expired"):
            self.otp.verify(second, code, purpose="website")
        with self.db.transaction() as q:
            row = q.execute("SELECT code_hash FROM email_otp_challenges WHERE challenge_id=?", (second,)).fetchone()
        self.assertNotIn(code, row["code_hash"])
        expired = self.otp.issue("website", "other@example.com")
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE email_otp_challenges SET expires_at=? WHERE challenge_id=?",
                      ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), expired))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.otp.verify(expired, self.sent[-1][1], purpose="website")


class CloudflareEmailTests(unittest.TestCase):
    def test_themed_email_and_rejected_delivery(self):
        class Response:
            status_code = 200
            def json(self):
                return {"success": True, "result": {"delivered": ["olu@example.com"], "queued": []}}
        class Client:
            request = None
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, **kwargs):
                Client.request = (url, kwargs)
                return Response()
        env = {"MAIL_FROM": "support@nextline.chat", "MAIL_SUPPORT": "support@nextline.chat",
               "CLOUDFLARE_EMAIL_API_TOKEN": "secret-token", "CLOUDFLARE_R2_ACCOUNT_ID": "account123"}
        with patch.dict("os.environ", env, clear=True), patch("car_finder.email_otp.httpx2.Client", Client):
            cloudflare_sender("olu@example.com", "123456")
        url, request = Client.request
        self.assertIn("accounts/account123/email/sending/send", url)
        self.assertEqual(request["json"]["reply_to"], "support@nextline.chat")
        self.assertIn("123456", request["json"]["html"])
        self.assertIn("#102d24", request["json"]["html"])
        self.assertIn("123456", request["json"]["text"])
        self.assertEqual(request["headers"]["Authorization"], "Bearer secret-token")
        Response.json = lambda self: {"success": True, "result": {"delivered": [], "queued": [],
                                                                     "suppressed_recipients": ["olu@example.com"]}}
        with patch.dict("os.environ", env, clear=True), patch("car_finder.email_otp.httpx2.Client", Client):
            with self.assertRaises(EmailUnavailable):
                cloudflare_sender("olu@example.com", "123456")


if __name__ == "__main__":
    unittest.main()

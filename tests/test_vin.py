from payment_fixtures import Provider, seed_legacy
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs
import unittest

import httpx2

from car_finder.accounts import Accounts
from car_finder.agent import Listing, SearchAnswer, render_answer
from car_finder.config import Settings
from car_finder.database import Database
from car_finder.goodcar import GoodCarClient
from car_finder.service import ConversationService, worker
from car_finder.storage import Inbox
from car_finder.telegram import TelegramError
from car_finder.vin import VinAuditClient, VinCheckError, VinCheckResult, VinReportIds, normalize_vin, render_vin_report


VIN = "1VXBR12EXCP901214"
URL = "https://example.com/cars/123"


def update(number, text, user=42):
    return {"update_id": number, "message": {"chat": {"id": user, "type": "private"},
                                              "from": {"id": user}, "text": text}}


class FakeChecker:
    def __init__(self):
        self.calls = []

    async def check(self, vin, *, request_id=None):
        self.calls.append(vin)
        return "History report for " + vin


class VinCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_delivery_retry_does_not_order_the_report_again(self):
        class Bot:
            def __init__(self):
                self.attempts = 0
                self.sent = []

            async def typing(self, chat):
                pass

            async def send_message(self, chat, text):
                self.attempts += 1
                if self.attempts == 1:
                    raise TelegramError("sendMessage", 429, 1)
                self.sent.append(text)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "bot.db"
            inbox = Inbox(path)
            accounts = Accounts(Database(path))
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            seed_legacy(accounts, 42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=1))
            checker, bot = FakeChecker(), Bot()
            inbox.ingest([update(1, "/vin " + VIN)])
            task = asyncio.create_task(worker(inbox, ConversationService(object(), accounts=accounts, vin_checker=checker), bot))
            try:
                async with asyncio.timeout(5):
                    while not bot.sent:
                        await asyncio.sleep(0.05)
                self.assertEqual(checker.calls, [VIN])
                self.assertIn(VIN, bot.sent[0])
                self.assertEqual(bot.attempts, 2)
                self.assertEqual(accounts.vin_used_today(42), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                inbox.close()

    async def test_free_expired_and_blocked_accounts_cannot_check_a_vin(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Database(Path(directory) / "bot.db"))
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            checker = FakeChecker()
            service = ConversationService(object(), accounts=accounts, vin_checker=checker)

            for command in ("/vin", "/vin invalid"):
                _, response = await service.respond(update(1, command))
                self.assertIn("17-character", response)
            _, response = await service.respond(update(2, "/vin " + VIN))
            self.assertIn("no VIN checks remaining", response)
            seed_legacy(accounts, 42, "tier1_weekly", datetime.now(timezone.utc) - timedelta(seconds=1))
            self.assertIn("no VIN checks remaining", (await service.respond(update(4, "/vin " + VIN)))[1])
            seed_legacy(accounts, 42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=1))
            accounts.set_blocked(42, True)
            self.assertIn("blocked", (await service.respond(update(5, "/vin " + VIN)))[1])
            self.assertEqual(checker.calls, [])

    async def test_search_plans_with_separate_vin_credit_can_check_a_vin_without_calling_the_search_agent(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Database(Path(directory) / "bot.db"))
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            checker = FakeChecker()
            service = ConversationService(object(), accounts=accounts, vin_checker=checker)
            for number, plan in enumerate(("tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly"), 1):
                user = 42 + number
                accounts.get_or_create(user, user)
                accounts.save_name(user, None)
                accounts.save_email(user, "customer@example.com")
                accounts.set_plan(user, plan, datetime.now(timezone.utc) + timedelta(days=1))
                Provider(accounts).pay(user, "vin_check")
                _, response = await service.respond(update(number, "/vin@CarBot " + VIN.lower(), user=user))
                self.assertIn("History report for " + VIN, response.text)
                service.finish_delivery(response, delivered=True)
            self.assertEqual(checker.calls, [VIN] * 4)
            self.assertEqual(accounts.used_today(42), 0)

            for text in ("/vin", "/vin too-short", "/vin " + VIN + " extra", "/vin 1VXBR12EICP901214"):
                self.assertIn("17-character", (await service.respond(update(10, text)))[1])
            self.assertEqual(len(checker.calls), 4)

            service.vin_checker = None
            self.assertIn("not configured", (await service.respond(update(11, "/vin " + VIN)))[1])

    async def test_block_status_is_rechecked_before_returning_a_report(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Database(Path(directory) / "bot.db"))
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            seed_legacy(accounts, 42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=1))

            class ExpiringChecker:
                async def check(self, vin, *, request_id=None):
                    accounts.set_blocked(42, True)
                    return "This report should not be returned"

            service = ConversationService(object(), accounts=accounts, vin_checker=ExpiringChecker())
            _, response = await service.respond(update(1, "/vin " + VIN))
            self.assertIn("blocked", response)
            self.assertNotIn("should not be returned", response)

    async def test_failed_and_undelivered_vin_checks_do_not_consume_allowance(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Database(Path(directory) / "bot.db"))
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            seed_legacy(accounts, 42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=1))

            class EmptyChecker:
                async def check(self, vin, *, request_id=None):
                    return VinCheckResult("No report available", has_report=False)

            service = ConversationService(object(), accounts=accounts, vin_checker=EmptyChecker())
            self.assertIn("No report", (await service.respond(update(1, "/vin " + VIN)))[1])
            self.assertEqual(accounts.vin_used_today(42), 0)
            service.vin_checker = FakeChecker()
            _, delivery = await service.respond(update(2, "/vin " + VIN))
            service.finish_delivery(delivery, delivered=False)
            self.assertEqual(accounts.vin_used_today(42), 0)
            _, delivery = await service.respond(update(3, "/vin " + VIN))
            service.finish_delivery(delivery, delivered=True)
            self.assertEqual(accounts.vin_used_today(42), 1)
            for number in range(6):
                self.assertTrue(accounts.reserve_vin(42, f"used-{number}"))
                accounts.finish_vin(f"used-{number}", delivered=True)
            self.assertIn("no VIN checks remaining", (await service.respond(update(4, "/vin " + VIN)))[1])

    async def test_goodcar_empty_response_does_not_consume_paid_vin_quota(self):
        calls = []

        def handle(request):
            calls.append(request)
            content = [] if len(calls) == 1 else {"vin": VIN, "make": "Toyota"}
            return httpx2.Response(200, json={"status": 200, "content": content})

        with TemporaryDirectory() as directory:
            database = Database(Path(directory) / "bot.db")
            accounts = Accounts(database)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            seed_legacy(accounts, 42, "tier1_weekly", datetime.now(timezone.utc) + timedelta(days=1))
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle), trust_env=False) as http:
                checker = GoodCarClient(database, "test", client=http)
                service = ConversationService(object(), accounts=accounts, vin_checker=checker)
                _, empty = await service.respond(update(1, "/vin " + VIN))
                self.assertIn("did not return", empty)
                self.assertEqual(accounts.vin_used_today(42), 0)
                _, delivery = await service.respond(update(2, "/vin " + VIN))
                self.assertIn("Toyota", delivery.text)
                service.finish_delivery(delivery, delivered=True)
                self.assertEqual(accounts.vin_used_today(42), 1)
                for number in range(6):
                    self.assertTrue(accounts.reserve_vin(42, f"used-{number}"))
                    accounts.finish_vin(f"used-{number}", delivered=True)
                _, denied = await service.respond(update(3, "/vin " + VIN))
                self.assertIn("no VIN checks remaining", denied)
                self.assertEqual(len(calls), 2)

    async def test_tier3_only_spends_paid_vin_credits_including_old_unlimited_records(self):
        for source in ("bachs", "legacy", "null_segment"):
            with self.subTest(source=source), TemporaryDirectory() as directory:
                accounts = Accounts(Database(Path(directory) / "bot.db"))
                accounts.get_or_create(42, 42)
                accounts.save_name(42, None)
                accounts.save_email(42, "customer@example.com")
                provider = Provider(accounts)
                if source == "legacy":
                    seed_legacy(accounts, 42, "tier3_monthly", datetime.now(timezone.utc) + timedelta(days=7))
                else:
                    provider.pay(42, "tier3_monthly")
                    if source == "null_segment":
                        with accounts.db.transaction(write=True) as q:
                            q.execute("UPDATE subscription_segments SET vin_limit=NULL WHERE user_id=42")
                checker = FakeChecker()
                service = ConversationService(object(), accounts=accounts, vin_checker=checker)
                _, profile = await service.respond(update(1, "/profile"))
                self.assertIn("Search results: Unlimited", profile)
                self.assertIn("VIN checks remaining: 0", profile)
                self.assertNotIn("VIN checks: Unlimited", profile)
                self.assertIn("no VIN checks remaining", (await service.respond(update(2, "/vin " + VIN)))[1])
                self.assertEqual(checker.calls, [])
                provider.pay(42, "vin_check")
                self.assertIn("VIN checks remaining: 1", (await service.respond(update(3, "/profile")))[1])
                _, response = await service.respond(update(4, "/vin " + VIN))
                service.finish_delivery(response, delivered=True)
                self.assertIn("VIN checks remaining: 0", (await service.respond(update(5, "/profile")))[1])
                self.assertIn("no VIN checks remaining", (await service.respond(update(6, "/vin " + VIN)))[1])
                self.assertEqual(checker.calls, [VIN])

    async def test_profile_shows_search_and_vin_allowances(self):
        with TemporaryDirectory() as directory:
            accounts = Accounts(Database(Path(directory) / "bot.db"))
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            service = ConversationService(object(), accounts=accounts, vin_checker=FakeChecker())
            _, profile = await service.respond(update(1, "/profile"))
            self.assertIn("Search results remaining today: 1", profile)
            self.assertIn("VIN checks remaining: 0", profile)
            expiry = datetime.now(timezone.utc) + timedelta(days=7)
            seed_legacy(accounts, 42, "tier1_weekly", expiry)
            for number in range(2):
                self.assertTrue(accounts.reserve_vin(42, f"profile-vin-{number}"))
                accounts.finish_vin(f"profile-vin-{number}", delivered=True)
            _, profile = await service.respond(update(2, "/profile"))
            self.assertIn("VIN checks remaining: 5", profile)
            self.assertNotIn("VIN checks remaining today", profile)
            seed_legacy(accounts, 42, "tier1_weekly", expiry + timedelta(days=7))
            _, profile = await service.respond(update(3, "/profile"))
            self.assertIn("VIN checks remaining: 5", profile)
            expected = expiry.astimezone(accounts.timezone).strftime("%d %b %Y at %H:%M %Z")
            self.assertIn(f"VIN allowance renews: {expected}", profile)

    def test_each_sourced_listing_shows_a_valid_vin_or_asks_the_seller(self):
        def listing(vin, url):
            return Listing(title="Car", url=url, price=None, mileage=None, location=None, condition=None,
                           transmission=None, details=[], missing_details=[], vin=vin)

        second = URL + "4"
        third = URL + "5"
        answer = SearchAnswer(kind="results", message="", listings=[
            listing(VIN.lower(), URL), listing(None, second), listing("1VXBR12EICP901214", third),
        ])
        response = {"output": [{"type": "web_search_call", "action": {"sources": [
            {"url": URL}, {"url": second}, {"url": third},
        ]}}]}
        text = render_answer(answer, [response])
        self.assertIn("VIN: " + VIN, text)
        self.assertIn("/vin " + VIN, text)
        self.assertEqual(text.count("VIN: Not found; ask the seller."), 2)
        self.assertNotIn("/vin 1VXBR12EICP901214", text)


class VinProviderTests(unittest.IsolatedAsyncioTestCase):
    def test_vin_validation_and_configuration(self):
        self.assertEqual(normalize_vin("  " + VIN.lower() + "  "), VIN)
        self.assertIsNone(normalize_vin("1VXBR12EICP901214"))
        self.assertIsNone(normalize_vin("1VXBR12EOCP901214"))
        self.assertIsNone(normalize_vin("1VXBR12EQCP901214"))
        self.assertIsNone(normalize_vin("ß" + VIN[:-2]))
        env = {"TELEGRAM_BOT_TOKEN": "bot", "OPENAI_API_KEY": "openai"}
        with self.assertRaises(ValueError):
            Settings.from_env({**env, "VINAUDIT_API_KEY": "only-one"})
        with self.assertRaises(ValueError):
            Settings.from_env({**env, "VIN_REPORT_REUSE_DAYS": "90"})
        settings = Settings.from_env({**env, "VINAUDIT_API_KEY": "secret-key", "VINAUDIT_USERNAME": "private-user",
                                      "VINAUDIT_PASSWORD": "secret-password", "VINAUDIT_TEST_MODE": "true"})
        self.assertTrue(settings.vinaudit_test_mode)
        for secret in ("secret-key", "private-user", "secret-password"):
            self.assertNotIn(secret, repr(settings))

    async def test_report_is_generated_once_and_retrieved_across_restarts(self):
        calls = []

        def handle(request):
            self.assertEqual(request.method, "POST")
            self.assertNotIn("secret", str(request.url))
            body = parse_qs(request.content.decode())
            calls.append((request.url.path, body))
            if request.url.path.endswith("/query"):
                return httpx2.Response(200, json={"success": True, "vin": VIN, "id": "S12345"})
            return httpx2.Response(200, json={
                "success": True, "vin": VIN, "date": "2026-11-19", "attributes": {"year": "2020", "make": "Toyota"},
                "titles": [{"date": "2024-01-02", "meter": "12000", "meter_unit": "M"}],
                "accidents": [{"date": "2025-01-02", "manner_of_collision": "REAR END"}], "thefts": [],
            })

        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "bot.db")
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                first = VinAuditClient(db, "secret-key", "user", "secret-password", client=http)
                text = await first.check(VIN)
                second = VinAuditClient(db, "secret-key", "user", "secret-password", client=http)
                repeated = await second.check(VIN)
            self.assertEqual(text, repeated)
            self.assertIn("2026-11-19", text)
            self.assertIn("REAR END", text)
            self.assertIn("12000", text)
            self.assertIn("Theft records: No records returned", text)
            self.assertIn("do not prove a clean history", text)
            self.assertEqual([path for path, _ in calls], ["/v2/query", "/v2/pullreport", "/v2/report"])
            self.assertEqual(calls[1][1]["id"], ["S12345"])
            self.assertEqual(calls[2][1]["id"], ["S12345"])

    async def test_timeout_retry_and_parallel_requests_reuse_the_same_id(self):
        calls = []
        failed = False

        async def handle(request):
            nonlocal failed
            body = parse_qs(request.content.decode())
            calls.append((request.url.path, body))
            if request.url.path.endswith("/query"):
                await asyncio.sleep(0.01)
                return httpx2.Response(200, json={"success": True, "id": "S1"})
            if request.url.path.endswith("/pullreport") and not failed:
                failed = True
                raise httpx2.ReadTimeout("secret-key", request=request)
            return httpx2.Response(200, json={"success": True, "vin": VIN, "accidents": []})

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = VinAuditClient(Database(Path(directory) / "bot.db"), "secret-key", "user", "pass", client=http)
                with self.assertRaises(VinCheckError) as caught:
                    await client.check(VIN)
                self.assertNotIn("secret-key", str(caught.exception))
                responses = await asyncio.gather(client.check(VIN), client.check(VIN))
                self.assertEqual(responses[0], responses[1])
            self.assertEqual([path for path, _ in calls], ["/v2/query", "/v2/pullreport", "/v2/pullreport", "/v2/report"])
            self.assertTrue(all(body["id"] == ["S1"] for _, body in calls[1:]))

    async def test_no_records_mismatch_pending_and_test_mode_are_clear(self):
        outcome = {"success": False, "error": "no_records", "error_message": "secret from provider"}

        def handle(request):
            if request.url.path.endswith("/query"):
                return httpx2.Response(200, json={"success": True, "id": "S2"})
            return httpx2.Response(200, json=outcome)

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = VinAuditClient(Database(Path(directory) / "bot.db"), "key", "user", "pass", test_mode=True, client=http)
                with self.assertRaises(VinCheckError) as caught:
                    await client.check(VIN)
                self.assertIn("no report", str(caught.exception))
                self.assertNotIn("secret", str(caught.exception))
                outcome.update({"success": False, "error": "incomplete_report"})
                with self.assertRaises(VinCheckError) as caught:
                    await client.check(VIN)
                self.assertIn("still being prepared", str(caught.exception))
                outcome.update({"success": True, "vin": "1VXBR12EXCP901213", "error": ""})
                with self.assertRaises(VinCheckError) as caught:
                    await client.check(VIN)
                self.assertIn("mismatched VIN", str(caught.exception))
                outcome["vin"] = VIN
                self.assertIn("TEST DATA", await client.check(VIN))

    def test_ids_are_shared_only_within_the_configured_reuse_window(self):
        with TemporaryDirectory() as directory:
            ids = VinReportIds(Database(Path(directory) / "bot.db"), reuse_days=30)
            now = datetime.now(timezone.utc)
            self.assertEqual(ids.remember(VIN, "live", "first", now), ("first", False))
            ids.mark_complete(VIN, "live", "first")
            self.assertEqual(ids.remember(VIN, "live", "other", now + timedelta(days=1)), ("first", True))
            self.assertEqual(ids.remember(VIN, "test", "test", now), ("test", False))
            self.assertEqual(ids.remember(VIN, "live", "fresh", now + timedelta(days=31)), ("fresh", False))

    def test_no_history_sections_are_not_described_as_a_clean_report(self):
        rendered = render_vin_report(VIN, {"vin": VIN, "success": True, "attributes": {"make": "Toyota"}})
        self.assertIn("did not include detailed history", rendered)
        self.assertNotIn("No records returned", rendered)
        flagged = render_vin_report(VIN, {"vin": VIN, "success": True, "clean": False})
        self.assertIn("Provider flagged title-brand, salvage or insurance records", flagged)

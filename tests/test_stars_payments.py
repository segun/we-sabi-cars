import asyncio
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx2

from car_finder.accounts import Accounts
from car_finder.analytics import Analytics
from car_finder.database import Database
from car_finder.management import Management
from car_finder.plans import PLANS, plan_expiry
from car_finder.service import ConversationService, run_bot, worker
from car_finder.storage import Inbox
from car_finder.telegram import TelegramClient


def text_update(number, text, user=42):
    return {"update_id": number, "message": {"chat": {"id": user, "type": "private"},
                                               "from": {"id": user}, "text": text}}


def receipt(invoice, *, charge="telegram-charge-1", amount=None):
    return {"currency": "XTR", "total_amount": amount if amount is not None else invoice["stars"],
            "invoice_payload": invoice["payload"], "telegram_payment_charge_id": charge}


class StarsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "app.db"
        self.db = Database(self.path)
        self.accounts = Accounts(self.db)
        Analytics(self.db)
        self.management = Management(self.db)
        self.management.save_payment_configuration({"payment_method": "stars"})
        for user in (42, 43):
            self.accounts.get_or_create(user, user)
            self.accounts.save_name(user, None)
            self.accounts.save_email(user, "customer@example.com")
        self.service = ConversationService(object(), accounts=self.accounts, management=self.management)
        self.stars = self.service.stars
        for user in (42, 43):
            self.stars.present_terms(user)
            self.stars.accept_terms(user)

    def tearDown(self):
        self.temp.cleanup()

    async def test_prices_invoice_and_support(self):
        expected = {"tier1_weekly": 1000, "tier1_monthly": 3000, "tier2_monthly": 10000, "tier3_monthly": 30000}
        for number, (code, price) in enumerate(expected.items(), 1):
            _, delivery = await self.service.respond(text_update(number, f"/stars {code}"))
            self.assertEqual(delivery.invoice["amount"], price)
            self.assertEqual(delivery.invoice["title"], PLANS[code].name)
            self.assertIn("no automatic renewal", delivery.invoice["description"])
            _, retry = await self.service.respond(text_update(number, f"/stars {code}"))
            self.assertEqual(delivery.invoice["payload"], retry.invoice["payload"])
        _, plans = await self.service.respond(text_update(20, "/plans"))
        self.assertIn("3,000 Stars/month", plans)
        self.assertIn("30,000 Stars/month", plans)
        self.assertNotIn("₦", plans)
        _, options = await self.service.respond(text_update(23, "/stars"))
        self.assertIn("/stars_tier2_monthly", options)
        self.assertIn("10 search results per day and 150 VIN checks per payment", options)
        _, selected = await self.service.respond(text_update(24, "/stars_tier2_monthly"))
        self.assertEqual(selected.invoice["amount"], 10000)
        _, support = await self.service.respond(text_update(21, "/paysupport"))
        self.assertIn("Telegram support", support)
        await self.service.respond(text_update(22, "/paysupport My purchase needs help"))
        self.assertEqual(self.management.messages(42)[0]["body"], "My purchase needs help")

    async def test_purchase_requires_terms_to_be_shown_and_accepted(self):
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM star_purchase_terms WHERE user_id=?", (42,))
        self.assertFalse(self.stars.accept_terms(42))
        _, terms = await self.service.respond(text_update(25, "/stars_tier1_weekly"))
        self.assertIn("Purchase terms", terms)
        self.assertIn("/agree_terms", terms)
        self.assertEqual(self.management.payments(), [])
        _, accepted = await self.service.respond(text_update(26, "/agree_terms"))
        self.assertIn("accepted", accepted)
        _, delivery = await self.service.respond(text_update(27, "/stars_tier1_weekly"))
        self.assertEqual(delivery.invoice["amount"], 1000)

    def test_checkout_binds_user_amount_plan_and_block_status(self):
        invoice = self.stars.create_invoice(42, "tier1_weekly", "one")
        query = {"from": {"id": 42}, "invoice_payload": invoice["payload"], "currency": "XTR", "total_amount": 1000}
        self.assertTrue(self.stars.validate_checkout(query))
        for changes in ({"from": {"id": 43}}, {"total_amount": 1}, {"currency": "USD"},
                        {"invoice_payload": "unknown"}, {"total_amount": True}):
            self.assertFalse(self.stars.validate_checkout({**query, **changes}))
        self.assertFalse(self.stars.validate_checkout(query, frozenset({43})))
        self.assertEqual(self.accounts.get(42).plan.code, "free")
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM star_purchase_terms WHERE user_id=?", (42,))
        self.assertFalse(self.stars.validate_checkout(query))
        self.stars.present_terms(42)
        self.stars.accept_terms(42)
        self.accounts.set_blocked(42, True)
        self.assertFalse(self.stars.validate_checkout(query))
        self.accounts.set_blocked(42, False)
        self.assertTrue(self.stars.validate_checkout(query))
        self.stars.complete(42, receipt(invoice))
        self.assertFalse(self.stars.validate_checkout(query))

    def test_old_unpaid_invoice_is_rejected_but_an_already_confirmed_payment_is_honored(self):
        invoice = self.stars.create_invoice(42, "tier1_weekly", "old-price")
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE star_invoices SET stars=300 WHERE payload=?", (invoice["payload"],))
        query = {"from": {"id": 42}, "invoice_payload": invoice["payload"], "currency": "XTR", "total_amount": 300}
        self.assertFalse(self.stars.validate_checkout(query))
        invoice["stars"] = 300
        self.assertEqual(self.stars.complete(42, receipt(invoice))["status"], "paid")
        self.assertEqual(self.accounts.get(42).plan.code, "tier1_weekly")

    async def test_success_is_atomic_idempotent_and_renews_same_plan(self):
        old_expiry = datetime.now(timezone.utc) + timedelta(days=5)
        self.accounts.set_plan(42, "tier2_monthly", old_expiry)
        self.assertTrue(self.accounts.reserve_vin(42, "stars-before-renewal"))
        self.accounts.finish_vin("stars-before-renewal", delivered=True)
        invoice = self.stars.create_invoice(42, "tier2_monthly", "renew")
        payment = receipt(invoice)
        update = {"update_id": 100, "message": {"chat": {"id": 42, "type": "private"},
                  "from": {"id": 42}, "successful_payment": payment}}
        _, message = await self.service.respond(update)
        self.assertIn("Payment received", message)
        expiry = self.accounts.get(42).plan_expires_at
        self.assertEqual(expiry, plan_expiry(PLANS["tier2_monthly"], old_expiry))
        self.assertIn("renewed VIN allowance starts", message)
        self.assertEqual(self.accounts.vin_used_in_allowance(42), 1)
        self.assertTrue(self.accounts.reserve_vin(42, "stars-after-renewal"))
        _, retry = await self.service.respond(update)
        self.assertEqual(self.accounts.get(42).plan_expires_at, expiry)
        self.assertEqual(self.accounts.vin_used_in_allowance(42), 2)
        self.assertIn("renewed VIN allowance starts", retry)
        self.assertEqual(self.accounts.vin_used_in_allowance(42, old_expiry), 0)
        with self.db.transaction() as q:
            changes = q.execute("SELECT COUNT(*) AS n FROM subscription_changes WHERE source='telegram_stars'").fetchone()["n"]
        self.assertEqual(changes, 1)
        self.assertEqual(self.management.payments()[0]["status"], "paid")

    def test_database_failure_cannot_leave_a_partial_payment_or_grant(self):
        invoice = self.stars.create_invoice(42, "tier1_weekly", "retry")
        with self.db.transaction(write=True) as q:
            q.execute("""CREATE TRIGGER fail_stars_change BEFORE INSERT ON subscription_changes
                         BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.stars.complete(42, receipt(invoice))
        self.assertEqual(self.accounts.get(42).plan.code, "free")
        self.assertEqual(self.management.payments(), [])
        with self.db.transaction(write=True) as q:
            q.execute("DROP TRIGGER fail_stars_change")
        self.assertEqual(self.stars.complete(42, receipt(invoice))["status"], "paid")
        self.assertEqual(self.accounts.get(42).plan.code, "tier1_weekly")

    def test_period_record_failure_cannot_leave_a_partial_payment_or_grant(self):
        invoice = self.stars.create_invoice(42, "tier1_weekly", "period-retry")
        with self.db.transaction(write=True) as q:
            q.execute("""CREATE TRIGGER fail_period_start BEFORE INSERT ON subscription_period_starts
                         BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.stars.complete(42, receipt(invoice))
        self.assertEqual(self.accounts.get(42).plan.code, "free")
        self.assertEqual(self.management.payments(), [])
        with self.db.transaction(write=True) as q:
            self.assertEqual(q.execute("SELECT COUNT(*) AS total FROM subscription_changes").fetchone()["total"], 0)
            q.execute("DROP TRIGGER fail_period_start")
        self.assertEqual(self.stars.complete(42, receipt(invoice))["status"], "paid")

    def test_mismatched_success_is_recorded_for_review_without_a_grant(self):
        invoice = self.stars.create_invoice(42, "tier3_monthly", "one")
        result = self.stars.complete(43, receipt(invoice))
        self.assertEqual(result["status"], "review")
        self.assertEqual(self.accounts.get(43).plan.code, "free")
        self.assertEqual(self.management.dashboard()["reported_payments"], 1)
        self.management.stars.acknowledge_issue(result["charge_id"], "admin")
        self.assertEqual(self.management.dashboard()["reported_payments"], 0)
        self.assertEqual(self.accounts.get(43).plan.code, "free")

    def test_refund_is_flagged_for_manual_access_review(self):
        invoice = self.stars.create_invoice(42, "tier1_weekly", "one")
        payment = receipt(invoice)
        self.stars.complete(42, payment)
        self.assertTrue(self.stars.mark_refunded(42, payment))
        self.assertEqual(self.management.dashboard()["reported_payments"], 1)
        self.assertEqual(self.management.payments()[0]["status"], "refunded")
        self.stars.acknowledge_issue(payment["telegram_payment_charge_id"], "admin")
        self.stars.mark_refunded(42, payment)
        self.assertEqual(self.management.dashboard()["reported_payments"], 0)

    async def test_payment_update_retries_after_database_failure(self):
        invoice = self.stars.create_invoice(42, "tier1_weekly", "retry-worker")
        update = {"update_id": 45, "message": {"chat": {"id": 42, "type": "private"},
                  "from": {"id": 42}, "successful_payment": receipt(invoice)}}
        inbox = Inbox(self.path)
        inbox.ingest([update])
        complete = self.stars.complete
        calls = 0

        def fail_once(user_id, payment):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise sqlite3.OperationalError("temporary failure")
            return complete(user_id, payment)

        self.stars.complete = fail_once
        done = asyncio.Event()

        class Bot:
            async def typing(self, chat):
                pass

            async def send_message(self, chat, text):
                done.set()

        task = asyncio.create_task(worker(inbox, self.service, Bot()))
        try:
            await asyncio.wait_for(done.wait(), timeout=6)
            self.assertEqual(calls, 2)
            self.assertEqual(self.accounts.get(42).plan.code, "tier1_weekly")
            self.assertEqual(self.management.payments()[0]["status"], "paid")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            inbox.close()

    async def test_polling_invoices_checks_out_and_activates(self):
        state = {"invoice": None, "approved": None, "message": None, "calls": []}
        done = asyncio.Event()

        async def handle(request):
            method = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content)
            state["calls"].append(method)
            if method == "getUpdates":
                if body["offset"] == 0:
                    return httpx2.Response(200, json={"ok": True, "result": [text_update(1, "/stars tier2_monthly")]})
                if body["offset"] == 2 and state["invoice"]:
                    query = {"id": "checkout", "from": {"id": 42}, "currency": "XTR",
                             "total_amount": 10000, "invoice_payload": state["invoice"]["payload"]}
                    return httpx2.Response(200, json={"ok": True, "result": [{"update_id": 2, "pre_checkout_query": query}]})
                if body["offset"] == 3 and state["approved"]:
                    payment = {"currency": "XTR", "total_amount": 10000,
                               "invoice_payload": state["invoice"]["payload"], "telegram_payment_charge_id": "charge-1"}
                    message = {"chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "successful_payment": payment}
                    return httpx2.Response(200, json={"ok": True, "result": [{"update_id": 3, "message": message}]})
                await asyncio.sleep(0.02)
                return httpx2.Response(200, json={"ok": True, "result": []})
            if method == "sendInvoice":
                state["invoice"] = body
            elif method == "answerPreCheckoutQuery":
                state["approved"] = body["ok"]
                self.assertEqual(self.accounts.get(42).plan.code, "free")
            elif method == "sendMessage":
                state["message"] = body["text"]
                done.set()
            return httpx2.Response(200, json={"ok": True, "result": True})

        inbox = Inbox(self.path)
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
            bot = TelegramClient("test", client)
            task = asyncio.create_task(run_bot(inbox, self.service, bot, workers=2))
            try:
                await asyncio.wait_for(done.wait(), timeout=6)
                self.assertEqual(state["invoice"]["currency"], "XTR")
                self.assertEqual(state["invoice"]["prices"], [{"label": "Tier 2 monthly", "amount": 10000}])
                self.assertNotIn("provider_token", state["invoice"])
                self.assertTrue(state["approved"])
                self.assertIn("Payment received", state["message"])
                self.assertEqual(self.accounts.get(42).plan.code, "tier2_monthly")
                self.assertLess(state["calls"].index("sendInvoice"), state["calls"].index("answerPreCheckoutQuery"))
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                inbox.close()

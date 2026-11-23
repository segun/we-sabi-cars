from email.message import Message
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from car_finder.admin_web import AdminApplication, AdminHandler
from car_finder.analytics import AgentUsage, RunUsage, combine_agent_usage
from car_finder.database import Database
from car_finder.telegram import TelegramError


class AdminHTTPTests(unittest.TestCase):
    """Exercise the actual HTTP handlers without opening a network socket."""

    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "admin.db")
        self.sent = []
        self.app = AdminApplication(self.db, "owner", "long-test-password",
                                    sender=lambda token, chat, text: self.sent.append((chat, text)))
        self.app.accounts.get_or_create(100, 100)
        self.app.accounts.save_name(100, "Customer")
        self.app.accounts.save_email(100, "person@example.com")
        self.cookie = self.csrf = ""

    def tearDown(self):
        self.temp.cleanup()

    def request(self, method, path, data=None, *, cookie=None, csrf=None):
        handler = AdminHandler.__new__(AdminHandler)
        handler.server = SimpleNamespace(application=self.app)
        handler.command = method
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.requestline = f"{method} {path} HTTP/1.1"
        handler.client_address = ("127.0.0.1", 12345)
        handler.headers = Message()
        handler.headers["Cookie"] = self.cookie if cookie is None else cookie
        handler.headers["X-CSRF-Token"] = self.csrf if csrf is None else csrf
        payload = json.dumps(data).encode() if data is not None else b""
        if data is not None:
            handler.headers["Content-Type"] = "application/json"
            handler.headers["Content-Length"] = str(len(payload))
        handler.rfile, handler.wfile = BytesIO(payload), BytesIO()
        (handler.do_GET if method == "GET" else handler.do_POST)()
        raw = handler.wfile.getvalue()
        head, body = raw.split(b"\r\n\r\n", 1)
        lines = head.decode().split("\r\n")
        status = int(lines[0].split()[1])
        headers = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
        return status, headers, json.loads(body) if headers.get("Content-Type", "").startswith("application/json") else body

    def login(self):
        status, headers, body = self.request("POST", "/api/login", {"username": "owner", "password": "long-test-password"})
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.csrf = body["csrf"]
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])

    def test_login_required_csrf_and_logout(self):
        status, _, _ = self.request("GET", "/api/data")
        self.assertEqual(status, 401)
        status, _, _ = self.request("POST", "/api/login", {"username": "owner", "password": "wrong"})
        self.assertEqual(status, 401)
        self.login()
        status, _, _ = self.request("POST", "/api/block", {"user_id": 100, "blocked": True}, csrf="wrong")
        self.assertEqual(status, 403)
        self.assertFalse(self.app.accounts.is_blocked(100))
        self.assertEqual(self.request("GET", "/api/data")[0], 200)
        self.assertEqual(self.request("POST", "/api/logout", {})[0], 200)
        self.assertEqual(self.request("GET", "/api/data")[0], 401)

    def test_logs_require_authentication_and_level_changes_require_csrf(self):
        self.assertEqual(self.request("GET", "/api/logs")[0], 401)
        self.assertEqual(self.request("GET", "/api/log-settings")[0], 401)
        self.assertEqual(self.request("POST", "/api/log-settings", {"level": "TRACE"})[0], 401)
        self.login()
        self.assertEqual(self.request("GET", "/api/log-settings")[2]["level"], "INFO")
        self.assertEqual(self.request("POST", "/api/log-settings", {"level": "TRACE"}, csrf="wrong")[0], 403)
        self.assertEqual(self.app.logs.level(), "INFO")
        self.assertEqual(self.request("POST", "/api/log-settings", {"level": "TRACE"})[0], 200)
        self.assertEqual(self.app.logs.level(), "TRACE")
        self.assertEqual(self.request("POST", "/api/log-settings", {"level": "VERBOSE"})[0], 400)

    def test_log_api_separates_services_and_validates_filters(self):
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        self.app.logs.write([
            {"created_at": now, "service": "bot", "level": "DEBUG", "logger": "car_finder.agent",
             "message": "bot search", "request_id": "telegram:123", "user_id": 100, "details": {"site": "cars.com"}},
            {"created_at": now, "service": "website", "level": "ERROR", "logger": "car_finder.website",
             "message": "website error", "request_id": None, "user_id": None, "details": {}},
            {"created_at": now, "service": "admin", "level": "INFO", "logger": "car_finder.admin_web",
             "message": "admin action", "request_id": None, "user_id": None, "details": {}},
        ])
        self.login()
        self.assertEqual([row["message"] for row in self.request("GET", "/api/logs")[2]["logs"]], ["bot search"])
        self.assertEqual([row["message"] for row in self.request("GET", "/api/logs?service=website")[2]["logs"]], ["website error"])
        self.assertEqual(len(self.request("GET", "/api/logs?service=all")[2]["logs"]), 3)
        filtered = self.request("GET", "/api/logs?service=bot&level=DEBUG&user_id=100&text=cars.com")[2]
        self.assertEqual(filtered["logs"][0]["request_id"], "telegram:123")
        for query in ("service=unknown", "level=INVALID", "before=0%20OR%201=1", "service=bot&service=admin", "unexpected=x"):
            with self.subTest(query=query):
                self.assertEqual(self.request("GET", "/api/logs?" + query)[0], 400)

    def test_admin_actions_and_arbitrary_message(self):
        self.login()
        status, _, _ = self.request("POST", "/api/grant", {"user_id": 100, "plan": "tier3_monthly"})
        self.assertEqual(status, 200)
        self.assertEqual(self.app.accounts.get(100).plan.code, "tier3_monthly")
        self.assertEqual(self.request("POST", "/api/block", {"user_id": 100, "blocked": True})[0], 200)
        self.assertTrue(self.app.accounts.is_blocked(100))
        self.assertEqual(self.request("POST", "/api/block", {"user_id": 100, "blocked": False})[0], 200)
        self.assertFalse(self.app.accounts.is_blocked(100))
        status, _, _ = self.request("POST", "/api/messages/send", {"user_id": 100, "message": "Your invoice is ready."})
        self.assertEqual(status, 200)
        self.assertEqual(self.sent, [(100, "Your invoice is ready.")])
        status, _, response = self.request("GET", "/api/data")
        self.assertEqual(status, 200)
        self.assertEqual(response["messages"][0]["status"], "sent")

    def test_web_payment_configuration_and_verification(self):
        self.login()
        _, _, initial = self.request("GET", "/api/data")
        self.assertEqual(initial["payment_settings"]["payment_method"], "bank")
        settings = {"ngn_bank": "Bank XYZ\nAccount 123", "usd_bank": "USD Bank", "usd_tier3_monthly": "60"}
        self.assertEqual(self.request("POST", "/api/payment-settings", settings)[0], 200)
        payment = self.app.management.create_payment(100, "tier3_monthly", "USD", "telegram:500")
        self.assertEqual(payment["expected_amount"], "60.00")
        self.app.management.report_payment(100, payment["reference"], 60)
        self.app.accounts.get_or_create(100, 7654321)
        status, _, result = self.request("POST", "/api/payments/review", {"reference": payment["reference"], "approve": True})
        self.assertEqual(status, 200)
        self.assertTrue(result["notification_sent"])
        account = self.app.accounts.get(100)
        self.assertEqual(account.plan.code, "tier3_monthly")
        self.assertEqual(len(self.sent), 1)
        chat, message = self.sent[0]
        self.assertEqual(chat, 7654321)
        self.assertIn("payment for Tier 3 monthly has been verified", message)
        self.assertIn(payment["reference"], message)
        self.assertIn(account.plan_expires_at.astimezone(self.app.accounts.timezone).strftime("%d %b %Y at %H:%M %Z"), message)
        self.assertIn("/profile", message)
        recorded = self.app.management.messages(100)
        self.assertEqual(len(recorded), 1)
        self.assertEqual((recorded[0]["body"], recorded[0]["status"]), (message, "sent"))
        self.assertEqual(self.request("POST", "/api/payments/review", {"reference": payment["reference"], "approve": True})[0], 400)
        self.assertEqual(len(self.sent), 1)

    def test_early_payment_notification_shows_when_new_allowance_starts(self):
        expiry = datetime.now(timezone.utc) + timedelta(days=5)
        self.app.accounts.set_plan(100, "tier1_weekly", expiry)
        self.assertTrue(self.app.accounts.reserve_vin(100, "old-allowance"))
        self.app.management.save_payment_configuration({"ngn_bank": "Example Bank"})
        payment = self.app.management.create_payment(100, "tier1_weekly", "NGN", "early-notice")
        self.app.management.report_payment(100, payment["reference"], "25000")
        self.assertTrue(self.app.review_payment(payment["reference"], approve=True))
        message = self.sent[-1][1]
        expected = expiry.astimezone(self.app.accounts.timezone).strftime("%d %b %Y at %H:%M %Z")
        self.assertIn(f"renewed VIN allowance starts {expected}", message)
        self.assertEqual(self.app.accounts.vin_allowance_status(100), (1, expiry))

    def test_payment_rejection_notifies_customer_without_changing_existing_plan(self):
        self.login()
        self.app.grant(100, "tier1_weekly")
        original_expiry = self.app.accounts.get(100).plan_expires_at
        self.app.management.save_payment_configuration({"ngn_bank": "Bank XYZ"})
        payment = self.app.management.create_payment(100, "tier3_monthly", "NGN", "reject-payment")
        self.app.management.report_payment(100, payment["reference"], 750000)

        status, _, result = self.request("POST", "/api/payments/review", {"reference": payment["reference"], "approve": False})
        self.assertEqual(status, 200)
        self.assertTrue(result["notification_sent"])
        self.assertEqual(self.app.accounts.get(100).plan.code, "tier1_weekly")
        self.assertEqual(self.app.accounts.get(100).plan_expires_at, original_expiry)
        self.assertEqual(len(self.sent), 1)
        chat, message = self.sent[0]
        self.assertEqual(chat, 100)
        self.assertIn("payment report for Tier 3 monthly was rejected", message)
        self.assertIn(payment["reference"], message)
        self.assertIn("No new plan was activated", message)
        self.assertIn("/paysupport", message)
        self.assertEqual(self.app.management.messages(100)[0]["status"], "sent")
        self.assertEqual(self.request("POST", "/api/payments/review", {"reference": payment["reference"], "approve": False})[0], 400)
        self.assertEqual(len(self.sent), 1)

    def test_payment_review_uses_the_telegram_client(self):
        from car_finder.admin_web import send_telegram

        self.login()
        self.app.sender = send_telegram
        self.app.token = "test-token"
        self.app.management.save_payment_configuration({"ngn_bank": "Bank XYZ"})
        payment = self.app.management.create_payment(100, "tier1_weekly", "NGN", "telegram-delivery")
        self.app.management.report_payment(100, payment["reference"], 25000)
        with patch("car_finder.admin_web.TelegramClient") as client_class:
            client = client_class.return_value
            client.send_message = AsyncMock()
            client.close = AsyncMock()
            status, _, result = self.request("POST", "/api/payments/review",
                                             {"reference": payment["reference"], "approve": True})
        self.assertEqual(status, 200)
        self.assertTrue(result["notification_sent"])
        client_class.assert_called_once_with("test-token")
        saved_message = self.app.management.messages(100)[0]["body"]
        client.send_message.assert_awaited_once_with(100, "Message from Car Finder admin:\n\n" + saved_message)
        client.close.assert_awaited_once()

    def test_payment_review_delivery_failure_is_reported_without_undoing_decision(self):
        self.login()
        self.app.management.save_payment_configuration({"ngn_bank": "Bank XYZ"})

        def failed(*_):
            raise TelegramError("sendMessage", 403)

        self.app.sender = failed
        for approve in (True, False):
            with self.subTest(approve=approve):
                payment = self.app.management.create_payment(100, "tier2_monthly", "NGN", f"failed-{approve}")
                self.app.management.report_payment(100, payment["reference"], 250000)
                with self.assertLogs("car_finder.admin_web", level="WARNING"):
                    status, _, result = self.request("POST", "/api/payments/review",
                                                     {"reference": payment["reference"], "approve": approve})
                self.assertEqual(status, 200)
                self.assertFalse(result["notification_sent"])
                self.assertEqual(self.app.accounts.get(100).plan.code, "tier2_monthly")
                saved = next(row for row in self.app.management.payments() if row["reference"] == payment["reference"])
                self.assertEqual(saved["status"], "verified" if approve else "rejected")
                message = next(row for row in self.app.management.messages(100) if payment["reference"] in row["body"])
                self.assertEqual((message["status"], message["error_code"]), ("failed", "403"))

    def test_invalid_payment_review_does_not_send_notification(self):
        self.login()
        self.app.management.save_payment_configuration({"ngn_bank": "Bank XYZ"})
        payment = self.app.management.create_payment(100, "tier2_monthly", "NGN", "underpayment")
        self.app.management.report_payment(100, payment["reference"], 10)
        status, _, _ = self.request("POST", "/api/payments/review", {"reference": payment["reference"], "approve": True})
        self.assertEqual(status, 400)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.app.management.messages(100), [])
        self.assertEqual(self.app.management.payments()[0]["status"], "reported")

    def test_web_switch_preserves_bank_configuration(self):
        self.login()
        self.assertEqual(self.request("POST", "/api/payment-settings", {
            "ngn_bank": "Bank XYZ\nAccount 00123", "usd_tier3_monthly": "60"})[0], 200)
        self.assertEqual(self.request("POST", "/api/payment-settings", {"payment_method": "stars"})[0], 200)
        _, _, result = self.request("GET", "/api/data")
        self.assertEqual(result["payment_settings"]["payment_method"], "stars")
        self.assertEqual(result["payment_settings"]["ngn_bank"], "Bank XYZ\nAccount 00123")
        self.assertEqual(result["payment_settings"]["usd_tier3_monthly"], "60.00")
        self.assertEqual(self.request("POST", "/api/payment-settings", {"payment_method": "other"})[0], 400)
        self.assertEqual(self.request("POST", "/api/payment-settings", {"payment_method": "bank"})[0], 200)
        self.assertEqual(self.app.management.payment_configuration()["ngn_bank"], "Bank XYZ\nAccount 00123")

    def test_payment_settings_remain_available_when_usage_fails(self):
        self.assertEqual(self.request("GET", "/api/payment-settings")[0], 401)
        self.login()
        with patch.object(self.app.analytics.tracking, "breakdown", side_effect=RuntimeError("sensitive details")):
            with self.assertLogs("car_finder.admin_web", level="ERROR") as logs:
                status, _, error = self.request("GET", "/api/data")
            self.assertEqual(status, 500)
            self.assertNotIn("sensitive details", str(error))
            self.assertNotIn("sensitive details", str(logs.output))

            status, _, settings = self.request("GET", "/api/payment-settings")
            self.assertEqual(status, 200)
            self.assertEqual(list(settings["ngn_prices"].values()), [25000, 75000, 250000, 750000])
            self.assertEqual(list(settings["star_prices"].values()), [1000, 3000, 10000, 30000])
            self.assertEqual([settings["payment_settings"][f"usd_{code}"] for code in
                              ("tier1_weekly", "tier1_monthly", "tier2_monthly", "tier3_monthly")],
                             ["20.00", "60.00", "200.00", "600.00"])

            self.assertEqual(self.request("POST", "/api/payment-settings", {
                "payment_method": "stars", "ngn_bank": "Bank\nAccount 00123", "usd_tier3_monthly": "425"})[0], 200)
            _, _, updated = self.request("GET", "/api/payment-settings")
            self.assertEqual(updated["payment_settings"]["payment_method"], "stars")
            self.assertEqual(updated["payment_settings"]["ngn_bank"], "Bank\nAccount 00123")
            self.assertEqual(updated["payment_settings"]["usd_tier3_monthly"], "425.00")

    def test_static_page_and_content_security_policy(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Car Finder", body)
        self.assertIn(b'name="payment_method"', body)
        self.assertIn(b'Bank transfer', body)
        self.assertIn(b'Telegram Stars', body)
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertEqual(self.request("GET", "/app.js")[0], 200)

    def test_customer_name_correction_keeps_usage_and_shows_search_breakdown(self):
        self.app.accounts.update_name(100, "Hi")
        self.app.analytics.record(100, "telegram:1", "example", "results", RunUsage(20, 0, 0, 5))
        search_id = self.app.analytics.tracking.active(100, "manual", "Find a Toyota in Lagos")
        self.app.analytics.record(100, "telegram:2", "example", "results", RunUsage(100, 0, 0, 10),
                                  search_id=search_id)
        self.assertEqual(self.request("GET", "/api/usage?user_id=100")[0], 401)
        self.login()
        status, _, _ = self.request("POST", "/api/customer/name", {"user_id": 100, "name": "Olusegun Akintayo"}, csrf="wrong")
        self.assertEqual(status, 403)
        self.assertEqual(self.request("POST", "/api/customer/name", {"user_id": 100, "name": "Olusegun Akintayo"})[0], 200)
        self.assertEqual(self.app.accounts.get(100).full_name, "Olusegun Akintayo")
        status, _, result = self.request("GET", "/api/usage?user_id=100")
        self.assertEqual(status, 200)
        self.assertEqual({row["kind"] for row in result["search_usage"]}, {"manual", "legacy_unknown"})
        self.assertEqual(sum(row["input_tokens"] for row in result["search_usage"]), 120)
        status, _, dashboard = self.request("GET", "/api/data")
        self.assertEqual(status, 200)
        self.assertEqual(dashboard["users"][0]["input_tokens"], 120)
        self.assertEqual(len(dashboard["search_usage"]), 2)

    def test_dashboard_reports_usage_by_agent_and_model(self):
        usage = combine_agent_usage((
            AgentUsage("Criteria", "gpt-6-luna", 1, RunUsage(100, 0, 0, 10, 0, Decimal("0.000015"))),
            AgentUsage("Search", "gpt-6.2-sol", 1, RunUsage(1000, 0, 0, 100, 1, Decimal("0.013"))),
        ))
        self.app.analytics.record(100, "telegram:1", "unused", "results", usage)
        self.login()
        status, _, dashboard = self.request("GET", "/api/data")
        self.assertEqual(status, 200)
        self.assertEqual(dashboard["totals"]["runs"], 1)
        self.assertEqual({item["model"] for item in dashboard["agent_usage"]}, {"gpt-6-luna", "gpt-6.2-sol"})
        self.assertEqual(sum(item["input_tokens"] for item in dashboard["agent_usage"]), 1100)

    def test_admin_can_change_models_with_authentication_and_csrf(self):
        self.assertEqual(self.request("GET", "/api/model-settings")[0], 401)
        self.login()
        status, _, settings = self.request("GET", "/api/model-settings")
        self.assertEqual(status, 200)
        self.assertEqual(settings["models"]["search"], "gpt-6.1-terra")
        self.assertEqual({model["id"] for model in settings["options"]},
                         {"gpt-6-luna", "gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra"})
        self.assertEqual(self.request("POST", "/api/model-settings", {"models": {"search": "gpt-6-luna"}},
                                      csrf="wrong")[0], 403)
        self.assertEqual(self.request("POST", "/api/model-settings", {"models": {"search": "bad-model"}})[0], 400)
        status, _, saved = self.request("POST", "/api/model-settings", {"models": {"search": "gpt-6-luna"}})
        self.assertEqual(status, 200)
        self.assertEqual(saved["models"]["search"], "gpt-6-luna")
        self.assertEqual(self.app.model_store.resolve(self.app.agent_models).search, "gpt-6-luna")


if __name__ == "__main__":
    unittest.main()

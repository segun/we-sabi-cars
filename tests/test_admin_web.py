from payment_fixtures import Provider, seed_legacy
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

    def request(self, method, path, data=None, *, cookie=None, csrf=None, address="127.0.0.1"):
        handler = AdminHandler.__new__(AdminHandler)
        handler.server = SimpleNamespace(application=self.app)
        handler.command = method
        handler.path = path
        handler.request_version = "HTTP/1.1"
        handler.requestline = f"{method} {path} HTTP/1.1"
        handler.client_address = (address, 12345)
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

    @patch("car_finder.login_attempts.time", return_value=1000.25)
    def test_account_cooldown_final_warning_and_persistent_lock(self, clock):
        page = self.request("GET", "/")[2]
        self.assertIn(b'aria-describedby="password-warning"', page)
        self.assertIn(b'Five consecutive incorrect passwords will permanently lock your account.', page)
        self.login()
        wrong = {"username": "owner", "password": "wrong"}
        correct = {"username": "owner", "password": "long-test-password"}
        for remaining in (4, 3):
            status, _, body = self.request("POST", "/api/login", wrong)
            self.assertEqual(status, 401)
            self.assertIn(f"{remaining} more failed attempts", body["error"])
        status, headers, body = self.request("POST", "/api/login", wrong, address="192.0.2.2")
        self.assertEqual((status, headers["Retry-After"]), (429, "300"))
        self.assertIn("5 minutes", body["error"])
        self.assertIn("2 more failed attempts", body["error"])
        self.assertNotIn("Set-Cookie", headers)
        clock.return_value += 299
        for credentials in (wrong, correct):
            status, headers, _ = self.request("POST", "/api/login", credentials)
            self.assertEqual((status, headers["Retry-After"]), (429, "1"))
        clock.return_value += 1
        status, _, body = self.request("POST", "/api/login", wrong)
        self.assertEqual(status, 401)
        self.assertIn("One more failed attempt will permanently lock", body["error"])
        status, headers, body = self.request("POST", "/api/login", wrong)
        self.assertEqual(status, 423)
        self.assertIn("permanently locked", body["error"])
        self.assertNotIn("Set-Cookie", headers)
        self.assertFalse(self.request("GET", "/api/session")[2]["authenticated"])
        self.app = AdminApplication(self.db, "owner", "long-test-password")
        clock.return_value += 365 * 86400
        self.assertEqual(self.request("POST", "/api/login", correct)[0], 423)

    def test_admin_success_resets_failures_and_unknown_names_do_not_count_against_owner(self):
        for _ in range(5):
            status, _, _ = self.request("POST", "/api/login", {"username": "unknown", "password": "wrong"})
            self.assertEqual(status, 401)
        wrong = {"username": "owner", "password": "wrong"}
        self.assertEqual(self.request("POST", "/api/login", wrong)[0], 401)
        self.assertEqual(self.request("POST", "/api/login", wrong)[0], 401)
        self.login()
        status, _, body = self.request("POST", "/api/login", wrong)
        self.assertEqual(status, 401)
        self.assertIn("4 more failed attempts", body["error"])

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

    def test_search_site_blacklist_requires_authentication_and_csrf(self):
        self.assertEqual(self.request("GET", "/api/search-settings")[0], 401)
        self.assertEqual(self.request("POST", "/api/search-settings", {"blocked_sites": []})[0], 401)
        self.login()
        self.assertEqual(self.request("GET", "/api/search-settings")[2]["blocked_sites"], [])
        self.assertEqual(self.request("POST", "/api/search-settings", {"blocked_sites": ["example.com"]}, csrf="bad")[0], 403)
        status, _, result = self.request("POST", "/api/search-settings", {
            "blocked_sites": ["https://WWW.Example.com/listing", "example.com", "shop.example.org"]})
        self.assertEqual(status, 200)
        self.assertEqual(result["blocked_sites"], ["example.com", "shop.example.org"])
        self.assertEqual(self.request("GET", "/api/search-settings")[2]["blocked_sites"], result["blocked_sites"])
        for invalid in (["example.com", "localhost"], "example.com", ["a.example"] * 101):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request("POST", "/api/search-settings", {"blocked_sites": invalid})[0], 400)
                self.assertEqual(self.app.search_blacklist.sites(), result["blocked_sites"])
        self.assertEqual(self.request("POST", "/api/search-settings", {"blocked_sites": []})[2]["blocked_sites"], [])

    def test_payment_history_is_read_only_and_has_no_checkout_secrets(self):
        self.login()
        provider = Provider(self.app.accounts)
        order = provider.pay(100, "tier1_weekly")
        _, _, data = self.request("GET", "/api/data")
        self.assertNotIn("payment_settings", data)
        payment, = data["payments"]
        self.assertEqual(payment["status"], "paid")
        self.assertEqual(payment["reference"], order["reference"])
        self.assertEqual(payment["fee_usd"], "0.65")
        self.assertFalse({"checkout_url","idempotency_key","bank_details"}.intersection(payment))
        for path in ("/api/payment-settings", "/api/payments/review", "/api/payments/stars-reviewed"):
            self.assertEqual(self.request("POST", path, {"reference":order["reference"], "approve":True})[0], 404)
        self.assertEqual(self.request("GET", "/api/payment-settings")[0], 404)

    def test_static_page_and_content_security_policy(self):
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"Car Finder", body)
        self.assertIn(b"Bachs", body)
        self.assertNotIn(b'Bank transfer', body)
        self.assertNotIn(b'Telegram Stars', body)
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

    def test_website_only_customer_usage_and_management(self):
        _, user_id = self.app.website_store.sign_in_verified("website@example.com", "Website Customer")
        self.assertLess(user_id, 0)
        manual = self.app.analytics.tracking.active(user_id, "manual", "Find a Toyota in Lagos")
        scheduled = self.app.analytics.tracking.scheduled_run(user_id, "schedule-1", "2026-11-24", "Find a Honda")
        self.app.analytics.record(user_id, "website:1", "example", "results", RunUsage(100, 0, 0, 10),
                                  search_id=manual)
        self.app.analytics.record(user_id, "website:2", "example", "results", RunUsage(200, 0, 0, 20),
                                  search_id=scheduled)
        self.app.analytics.record(100, "telegram:1", "example", "results", RunUsage(900, 0, 0, 90))

        self.login()
        status, _, dashboard = self.request("GET", "/api/data")
        self.assertEqual(status, 200)
        customer = next(row for row in dashboard["users"] if row["user_id"] == user_id)
        self.assertEqual(customer["channel"], "website")
        self.assertEqual(customer["input_tokens"], 300)
        status, _, usage = self.request("GET", f"/api/usage?user_id={user_id}")
        self.assertEqual(status, 200)
        self.assertEqual({row["kind"]: row["input_tokens"] for row in usage["search_usage"]},
                         {"manual": 100, "scheduled": 200})
        self.assertTrue(all(row["user_id"] == user_id for row in usage["search_usage"]))

        self.assertEqual(self.request("POST", "/api/messages/read", {"user_id": user_id})[0], 200)
        self.assertEqual(self.request("POST", "/api/customer/name", {"user_id": user_id, "name": "New Name"})[0], 200)
        self.assertEqual(self.app.accounts.get(user_id).full_name, "New Name")
        self.assertEqual(self.request("POST", "/api/grant", {"user_id": user_id, "plan": "tier3_monthly"})[0], 200)
        self.assertEqual(self.app.accounts.get(user_id).plan.code, "tier3_monthly")
        self.assertEqual(self.request("POST", "/api/block", {"user_id": user_id, "blocked": True})[0], 200)
        self.assertTrue(self.app.accounts.is_blocked(user_id))
        self.assertEqual(self.request("POST", "/api/block", {"user_id": user_id, "blocked": False})[0], 200)
        self.assertFalse(self.app.accounts.is_blocked(user_id))
        self.assertEqual(self.request("POST", "/api/messages/send", {"user_id": user_id, "message": "Hello from admin"})[0], 200)
        messages, _ = self.app.website_store.messages(user_id)
        self.assertTrue(any(message["text"] == "Hello from admin" and message["role"] == "admin" for message in messages))
        self.assertEqual(self.sent, [])

    def test_customer_usage_rejects_invalid_or_out_of_range_ids(self):
        self.login()
        for query in ("", "user_id=", "user_id=-", "user_id=--1", "user_id=1.0",
                      "user_id=1%20OR%201=1", "user_id=%C2%B2", "user_id=100&user_id=-1",
                      "user_id=100&user_id=", "user_id=9223372036854775808",
                      "user_id=-9223372036854775809", "user_id=" + "9" * 100):
            with self.subTest(query=query):
                status, _, body = self.request("GET", "/api/usage?" + query)
                self.assertEqual(status, 400)
                self.assertEqual(body["error"], "Choose a valid user")
        for user_id in (100, -1_000_000_000_034, -(2**63), 2**63 - 1):
            with self.subTest(user_id=user_id):
                self.assertEqual(self.request("GET", f"/api/usage?user_id={user_id}")[0], 200)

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

from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import unittest

from car_finder.contact import ContactUnavailable, feedback_email_html, send_contact_feedback
from car_finder.database import Database
from car_finder.email_otp import EmailOTP
from car_finder.website import WebsiteApplication, WebsiteHandler


class ContactHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        database = Database(Path(self.temp.name) / "test.db")
        otp = EmailOTP(database, "test-secret-" * 5, sender=lambda *args: None)
        self.sent = []
        self.app = WebsiteApplication(database, otp=otp, contact_sender=lambda *args: self.sent.append(args))

    def request(self, method, path, data=None, *, peer="127.0.0.1", real_ip=None):
        handler = WebsiteHandler.__new__(WebsiteHandler)
        handler.server = SimpleNamespace(application=self.app)
        handler.command, handler.path, handler.request_version = method, path, "HTTP/1.1"
        handler.requestline, handler.client_address = f"{method} {path} HTTP/1.1", (peer, 12345)
        handler.headers = Message()
        if real_ip is not None:
            handler.headers["X-Real-IP"] = real_ip
        payload = json.dumps(data).encode() if data is not None else b""
        if data is not None:
            handler.headers["Content-Type"] = "application/json"
            handler.headers["Content-Length"] = str(len(payload))
        handler.rfile, handler.wfile = BytesIO(payload), BytesIO()
        (handler.do_GET if method == "GET" else handler.do_POST)()
        headers, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
        status = int(headers.decode().splitlines()[0].split()[1])
        return status, json.loads(body) if b"application/json" in headers else body

    def test_contact_is_reachable_from_both_pages_without_signing_in(self):
        status, page = self.request("GET", "/contact?from=chat")
        self.assertEqual(status, 200)
        self.assertIn(b'contact-form', page)
        self.assertEqual(self.request("GET", "/assets/contact.js")[0], 200)
        for path in ("/", "/chat"):
            _, page = self.request("GET", path)
            self.assertIn(b"/contact?from=", page)
        status, result = self.request("POST", "/api/contact", {
            "email": "  person@example.com  ", "message": "  The search needs work.  ", "source": "chat"})
        self.assertEqual((status, result), (202, {"ok": True}))
        self.assertEqual(self.sent, [("person@example.com", "The search needs work.", "chat")])

    def test_email_and_message_are_required_and_header_injection_is_rejected(self):
        for body in (
            {"email": "", "message": "A message"},
            {"email": "not-an-email", "message": "A message"},
            {"email": "victim@example.com\nBcc:evil@example.com", "message": "A message"},
            {"email": "person@example.com", "message": "  "},
            {"email": "person@example.com", "message": "x" * 3001},
            {"email": ["person@example.com"], "message": "A message"},
        ):
            self.assertEqual(self.request("POST", "/api/contact", body)[0], 400)
        self.assertEqual(self.sent, [])

    def test_failure_is_not_reported_as_success(self):
        def fail(*args):
            raise ContactUnavailable("Could not send. Please try again.")
        self.app.contact_sender = fail
        status, result = self.request("POST", "/api/contact", {"email": "person@example.com", "message": "Need help"})
        self.assertEqual(status, 503)
        self.assertIn("try again", result["error"])

    def test_rate_limits_use_proxy_address_only_from_loopback(self):
        for number in range(5):
            status, _ = self.request("POST", "/api/contact", {"email": f"p{number}@example.com", "message": "Need help"},
                                     peer="192.0.2.1", real_ip=f"192.0.2.{number + 20}")
            self.assertEqual(status, 202)
        self.assertEqual(self.request("POST", "/api/contact", {"email": "another@example.com", "message": "Need help"},
                                      peer="192.0.2.1", real_ip="192.0.2.99")[0], 429)
        for number in range(6):
            status, _ = self.request("POST", "/api/contact", {"email": f"other{number}@example.com", "message": "Need help"},
                                     real_ip=f"198.51.100.{number + 1}")
            self.assertEqual(status, 202)

    def test_same_email_is_rate_limited_across_ip_addresses(self):
        for number in range(3):
            status, _ = self.request("POST", "/api/contact", {"email": "person@example.com", "message": "Need help"},
                                     real_ip=f"203.0.113.{number + 1}")
            self.assertEqual(status, 202)
        self.assertEqual(self.request("POST", "/api/contact", {"email": "PERSON@example.com", "message": "Need help"},
                                      real_ip="203.0.113.5")[0], 429)


class ContactEmailTests(unittest.TestCase):
    def test_email_escapes_customer_content(self):
        body = feedback_email_html("a@example.com", "A <script>alert('x')</script> & more\nSecond line", "chat")
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertIn("&amp; more<br>Second line", body)
        self.assertIn("a@example.com", body)

    def test_cloudflare_sends_to_support_with_customer_reply_to(self):
        client = MagicMock()
        response = MagicMock(status_code=200)
        response.json.return_value = {"success": True, "result": {"queued": ["support@nextline.chat"], "delivered": []}}
        client.post.return_value = response
        context = MagicMock()
        context.__enter__.return_value = client
        env = {"MAIL_FROM": "support@nextline.chat", "MAIL_SUPPORT": "support@nextline.chat",
               "CLOUDFLARE_EMAIL_API_TOKEN": "fake-token", "CLOUDFLARE_R2_ACCOUNT_ID": "fake-account"}
        with patch.dict(os.environ, env, clear=True), patch("car_finder.contact.httpx2.Client", return_value=context):
            send_contact_feedback("user@example.com", "Please help me.", "home")
        args, kwargs = client.post.call_args
        self.assertIn("/accounts/fake-account/email/sending/send", args[0])
        payload = kwargs["json"]
        self.assertEqual(payload["from"], "support@nextline.chat")
        self.assertEqual(payload["to"], "support@nextline.chat")
        self.assertEqual(payload["reply_to"], "user@example.com")
        self.assertIn("Please help me.", payload["text"])
        self.assertIn("Please help me.", payload["html"])

    def test_missing_or_rejected_cloudflare_delivery_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(ContactUnavailable):
            send_contact_feedback("user@example.com", "Please help me.", "home")
        client = MagicMock()
        client.post.return_value = MagicMock(status_code=200, json=lambda: {"success": True, "result": {"queued": []}})
        context = MagicMock()
        context.__enter__.return_value = client
        env = {"MAIL_FROM": "support@nextline.chat", "CLOUDFLARE_EMAIL_API_TOKEN": "fake-token",
               "CLOUDFLARE_R2_ACCOUNT_ID": "fake-account"}
        with patch.dict(os.environ, env, clear=True), patch("car_finder.contact.httpx2.Client", return_value=context):
            with self.assertRaises(ContactUnavailable):
                send_contact_feedback("user@example.com", "Please help me.", "home")


if __name__ == "__main__":
    unittest.main()

from email.message import Message
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx2

from car_finder.database import Database
from car_finder.goodcar import GoodCarClient, render_goodcar_response
from car_finder.report_proxy import ReportProxy, public_report_link, rewrite_report_links
from car_finder.website import WebsiteHandler


VIN = "1HGCM82633A004352"
SHARE_ID = "1795506172TestExample123"
UPSTREAM = "https://goodcar.com/share-report/" + SHARE_ID
PUBLIC = "https://nextline.chat/vin-report/" + SHARE_ID


def website_request(proxy, path):
    handler = WebsiteHandler.__new__(WebsiteHandler)
    app = SimpleNamespace(report_proxy=proxy, allow=lambda *args: True)
    handler.server = SimpleNamespace(application=app)
    handler.command, handler.path, handler.request_version = "GET", path, "HTTP/1.1"
    handler.requestline, handler.client_address = "GET " + path + " HTTP/1.1", ("127.0.0.1", 1234)
    handler.headers, handler.rfile, handler.wfile = Message(), BytesIO(), BytesIO()
    handler.do_GET()
    headers, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
    return headers.decode(), body


class ReportLinkTests(TestCase):
    def test_share_url_becomes_our_url_and_unsafe_urls_are_rejected(self):
        self.assertEqual(public_report_link(UPSTREAM, "https://nextline.chat"), PUBLIC)
        self.assertEqual(rewrite_report_links("Report: " + UPSTREAM, "https://nextline.chat"), "Report: " + PUBLIC)
        for bad in (
            "http://goodcar.com/share-report/abc", "https://goodcar.com.evil.test/share-report/abc",
            "https://goodcar.com@evil.test/share-report/abc", "https://goodcar.com:444/share-report/abc",
            "https://goodcar.com/share-report/../../secret", "https://goodcar.com/share-report/abc?next=evil",
            "https://goodcar.com/private/abc", "https://goodcar.com/share-report/abc#token",
        ):
            with self.subTest(url=bad):
                self.assertIsNone(public_report_link(bad, "https://nextline.chat"))

    def test_report_with_only_a_valid_share_link_is_still_delivered(self):
        result = render_goodcar_response(VIN, {"content": {"sharableReportLink": UPSTREAM}}, report_url=PUBLIC)
        self.assertTrue(result.has_report)
        self.assertIn(PUBLIC, result)

    def test_old_website_report_links_are_updated_when_chat_history_is_read(self):
        old = "VIN history report: " + VIN + "\nFull GoodCar report: " + UPSTREAM
        app = SimpleNamespace(
            store=SimpleNamespace(session=lambda token: {"user_id": 42, "email": "customer@example.com"},
                                  messages=lambda user: ([{"role": "assistant", "text": old}], False)),
            accounts=SimpleNamespace(email_verified=lambda *args: True), website_public_url="https://nextline.chat")
        handler = WebsiteHandler.__new__(WebsiteHandler)
        handler.server = SimpleNamespace(application=app)
        handler.command, handler.path, handler.request_version = "GET", "/api/messages", "HTTP/1.1"
        handler.requestline, handler.client_address = "GET /api/messages HTTP/1.1", ("127.0.0.1", 1234)
        handler.headers, handler.rfile, handler.wfile = Message(), BytesIO(), BytesIO()
        handler.do_GET()
        headers, body = handler.wfile.getvalue().split(b"\r\n\r\n", 1)
        self.assertIn(b"200 OK", headers)
        text = json.loads(body)["messages"][0]["text"]
        self.assertIn(PUBLIC, text)
        self.assertNotIn("goodcar.com", text)

    def test_html_and_assets_are_proxied_with_sandboxed_browser_access(self):
        calls = []
        def provider(request):
            calls.append(request)
            self.assertNotIn("cookie", request.headers)
            self.assertNotIn("authorization", request.headers)
            if request.url.path.startswith("/share-report/"):
                return httpx2.Response(200, headers={"Content-Type": "text/html; charset=utf-8", "Set-Cookie": "secret=1"},
                    text='<!doctype html><html><head><link href="/css/report.css" rel="stylesheet"></head>'
                         '<body><h1>Original vehicle report</h1><img src="https://goodcar.com/images/car.png">'
                         '<img srcset="/images/a.png 1x, /images/b.png 2x">'
                         '<script>fetch("/api/report");</script></body></html>')
            return httpx2.Response(200, headers={"Content-Type": "text/css"}, text="body{background:url(/images/bg.png)}")
        proxy = ReportProxy(transport=httpx2.MockTransport(provider))
        headers, wrapper = website_request(proxy, "/vin-report/" + SHARE_ID)
        self.assertIn("200 OK", headers)
        self.assertIn(b'sandbox="allow-scripts allow-modals allow-downloads"', wrapper)
        headers, body = website_request(proxy, "/vin-report-content/share-report/" + SHARE_ID)
        self.assertIn("200 OK", headers)
        self.assertIn("sandbox allow-scripts", headers)
        self.assertIn("X-Frame-Options: SAMEORIGIN", headers)
        self.assertIn("Cache-Control: no-store", headers)
        self.assertNotIn("Set-Cookie", headers)
        html = body.decode()
        self.assertIn("Original vehicle report", html)
        self.assertIn('href="/vin-report-content/css/report.css"', html)
        self.assertIn('src="/vin-report-content/images/car.png"', html)
        self.assertIn('/vin-report-content/images/a.png 1x, /vin-report-content/images/b.png 2x', html)
        self.assertIn('fetch("/vin-report-content/api/report")', html)
        self.assertNotIn("goodcar.com", html)
        headers, body = website_request(proxy, "/vin-report-content/css/report.css")
        self.assertIn(b"url(/vin-report-content/images/bg.png)", body)
        self.assertEqual(calls[0].url.host, "goodcar.com")

    def test_proxy_rejects_traversal_and_offsite_redirects(self):
        calls = []
        def provider(request):
            calls.append(request)
            return httpx2.Response(302, headers={"Location": "https://attacker.example/steal"})
        proxy = ReportProxy(transport=httpx2.MockTransport(provider))
        for path in ("../etc/passwd", "%2e%2e/secret", "%2f%2fevil.test", "a%5cb"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                proxy.get(path)
        self.assertFalse(calls)
        with self.assertRaises(ValueError):
            proxy.get("share-report/example")
        self.assertEqual(len(calls), 1)


class ReportRecoveryTests(IsolatedAsyncioTestCase):
    async def test_interrupted_render_resumes_without_another_paid_lookup(self):
        calls = []
        def provider(request):
            calls.append(request)
            return httpx2.Response(200, json={"status": 200, "content": {
                "section_mileage": {"lastReportedMileage": "148,985"}, "sharableReportLink": UPSTREAM}})
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.sqlite")
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(provider)) as http:
                checker = GoodCarClient(db, "key", client=http)
                with patch("car_finder.goodcar.render_goodcar_response", side_effect=RuntimeError("interrupted")):
                    first = await checker.check(VIN, request_id="telegram:10")
                self.assertFalse(first.has_report)
                resumed = await checker.check(VIN, request_id="telegram:10")
                self.assertTrue(resumed.has_report)
                self.assertIn(PUBLIC, resumed)
                self.assertNotIn("goodcar.com", resumed)
                self.assertEqual(len(calls), 1)

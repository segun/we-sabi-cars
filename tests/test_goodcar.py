import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs

import httpx2

from car_finder.config import Settings
from car_finder.database import Database
from car_finder.goodcar import GoodCarClient, GoodCarRequests, NO_DETAILS, UNCERTAIN, render_goodcar_response
from car_finder.vin import VinCheckError


VIN = "1HGCM82633A004352"


class GoodCarTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_uses_bearer_header_form_data_and_replays_result(self):
        calls = []

        def handle(request):
            calls.append(request)
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), "https://goodcar.com/business/api/vin-report-comprehensive")
            self.assertEqual(request.headers["authorization"], "Bearer private-test-key")
            self.assertEqual(parse_qs(request.content.decode()), {"vin": [VIN]})
            return httpx2.Response(200, json={"status": 200, "content": {
                "success": 1, "reportId": "report-123", "content": {
                    "vin": VIN, "vehicle": {"make": "Honda", "model": "Accord"},
                    "accidents": [{"date": "2020-01-02", "description": "rear damage"}],
                    "sharableReportLink": "https://goodcar.com/share-report/example123",
                },
            }, "errors": []})

        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "bot.db")
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = GoodCarClient(db, "private-test-key", client=http)
                result = await client.check(VIN.lower(), request_id="telegram:1")
                restarted = GoodCarClient(db, "private-test-key", client=http)
                replayed = await restarted.check(VIN, request_id="telegram:1")
            self.assertEqual(result, replayed)
            self.assertTrue(result.has_report)
            self.assertTrue(replayed.has_report)
            self.assertEqual(len(calls), 1)
            self.assertNotIn("goodcar", result.lower())
            self.assertIn("https://nextline.chat/vin-report/", result)
            self.assertIn("Honda", result)
            self.assertIn("rear damage", result)
            self.assertIn("do not prove a clean history", result)
            self.assertNotIn("private-test-key", result)

    async def test_timeout_or_restart_does_not_repeat_a_possibly_billed_request(self):
        calls = []

        def handle(request):
            calls.append(request)
            raise httpx2.ReadTimeout("should never be shown", request=request)

        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "bot.db")
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = GoodCarClient(db, "private-test-key", client=http)
                first = await client.check(VIN, request_id="telegram:12")
                self.assertEqual(first, UNCERTAIN)
                self.assertFalse(first.has_report)
                replayed = await client.check(VIN, request_id="telegram:12")
                self.assertEqual(replayed, UNCERTAIN)
                self.assertFalse(replayed.has_report)
                self.assertEqual(len(calls), 1)
                self.assertEqual(await client.check(VIN, request_id="telegram:13"), UNCERTAIN)
                self.assertEqual(len(calls), 2)

                # A process crash after claiming the request is ambiguous too.
                GoodCarRequests(db).claim("telegram:14", VIN)
                self.assertEqual(await client.check(VIN, request_id="telegram:14"), UNCERTAIN)
                self.assertEqual(len(calls), 2)

    async def test_parallel_delivery_of_the_same_update_only_calls_goodcar_once(self):
        calls = []

        async def handle(request):
            calls.append(request)
            await asyncio.sleep(0.02)
            return httpx2.Response(200, json={"status": 200, "content": {"make": "Honda"}, "errors": []})

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = GoodCarClient(Database(Path(directory) / "bot.db"), "key", client=http)
                results = await asyncio.gather(client.check(VIN, request_id="telegram:7"),
                                               client.check(VIN, request_id="telegram:7"))
                self.assertEqual(len(calls), 1)
                self.assertIn("Honda", results[0])
                self.assertEqual(results[1], UNCERTAIN)
                self.assertEqual(await client.check(VIN, request_id="telegram:7"), results[0])

    async def test_invalid_vin_and_collision_never_call_the_provider(self):
        calls = []

        def handle(request):
            calls.append(request)
            return httpx2.Response(200, json={"status": 200, "content": {"make": "Honda"}})

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = GoodCarClient(Database(Path(directory) / "bot.db"), "key", client=http)
                with self.assertRaises(VinCheckError):
                    await client.check("bad-vin", request_id="telegram:1")
                self.assertEqual(len(calls), 0)
                await client.check(VIN, request_id="telegram:2")
                with self.assertRaises(VinCheckError):
                    await client.check("1VXBR12EXCP901214", request_id="telegram:2")
                self.assertEqual(len(calls), 1)

    async def test_provider_http_error_does_not_expose_details(self):
        def handle(request):
            return httpx2.Response(401, json={"status": 401, "message": "secret error detail"})

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = GoodCarClient(Database(Path(directory) / "bot.db"), "secret-key", client=http)
                result = await client.check(VIN, request_id="telegram:3")
                self.assertIn("unavailable", result)
                self.assertNotIn("secret", result)

    async def test_older_completed_requests_keep_report_status_on_retry(self):
        def handle(request):
            raise AssertionError("A saved request must not call the provider again")

        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "bot.db")
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle), trust_env=False) as http:
                client = GoodCarClient(db, "key", client=http)
                with db.transaction(write=True) as q:
                    for request_id, response in (
                        ("old-report", f"VIN history report: {VIN}\nSource: GoodCar\nData"),
                        ("old-error", UNCERTAIN),
                    ):
                        q.execute("INSERT INTO goodcar_vin_requests(request_id,vin,status,response,created_at) VALUES (?, ?, ?, ?, ?)",
                                  (request_id, VIN, "completed", response, "2026-11-19T00:00:00+00:00"))
                self.assertTrue((await client.check(VIN, request_id="old-report")).has_report)
                self.assertFalse((await client.check(VIN, request_id="old-error")).has_report)

    async def test_redirect_stays_on_a_goodcar_https_host(self):
        calls = []

        def handle(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx2.Response(307, headers={"Location": "https://www.goodcar.com/new-endpoint"})
            return httpx2.Response(200, json={"status": 200, "content": {"make": "Honda"}})

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = GoodCarClient(Database(Path(directory) / "bot.db"), "private-key", client=http)
                self.assertIn("Honda", await client.check(VIN, request_id="telegram:4"))
                self.assertEqual(len(calls), 2)
                self.assertEqual(calls[1].method, "POST")
                self.assertEqual(parse_qs(calls[1].content.decode()), {"vin": [VIN]})

    async def test_redirect_never_sends_the_key_to_another_host(self):
        calls = []

        def handle(request):
            calls.append(request)
            return httpx2.Response(307, headers={"Location": "https://elsewhere.example/report"})

        with TemporaryDirectory() as directory:
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                client = GoodCarClient(Database(Path(directory) / "bot.db"), "private-key", client=http)
                self.assertEqual(await client.check(VIN, request_id="telegram:5"), UNCERTAIN)
                self.assertEqual(len(calls), 1)

    def test_documented_empty_and_error_shapes_are_not_called_clean(self):
        self.assertEqual(render_goodcar_response(VIN, {"status": 200, "content": [], "errors": {}}), NO_DETAILS)
        pending = render_goodcar_response(VIN, {"status": 200, "content": {
            "success": 1, "content": None, "reportId": "abc-123",
        }, "errors": []})
        self.assertIn("did not return vehicle history details", pending)
        self.assertIn("abc-123", pending)
        self.assertNotIn("no accidents", pending.lower())
        error = render_goodcar_response(VIN, {"status": 422, "content": [], "errors": {"vin": ["bad"]}})
        self.assertIn("could not validate", error)
        self.assertNotIn("secret", render_goodcar_response(VIN, {"message": "secret", "code": 500}))

    def test_configuration_does_not_expose_the_goodcar_key(self):
        settings = Settings.from_env({"TELEGRAM_BOT_TOKEN": "bot", "OPENAI_API_KEY": "openai",
                                      "GOODCAR_API_KEY": "private-key"})
        self.assertEqual(settings.goodcar_api_key, "private-key")
        self.assertNotIn("private-key", repr(settings))

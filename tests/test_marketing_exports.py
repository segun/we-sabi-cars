from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
import uuid

from car_finder.accounts import Accounts
from car_finder.database import Database
from car_finder.marketing import Marketing
from car_finder.marketing_exports import MarketingExporter, configuration_status
from car_finder.website_store import WebsiteStore


class Response:
    def __init__(self, status, body):
        self.status_code, self.body = status, body
    def json(self):
        return self.body


class Client:
    def __init__(self, response):
        self.response, self.calls = response, []
    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class MarketingExportTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "campaigns.db")
        self.accounts, self.store, self.marketing = Accounts(self.db), WebsiteStore(self.db), Marketing(self.db)
        self.env = {"META_PIXEL_ID":"123456", "META_CONVERSIONS_ACCESS_TOKEN":"secret-meta",
                    "TIKTOK_PIXEL_ID":"ABCD1234", "TIKTOK_EVENTS_ACCESS_TOKEN":"secret-tiktok",
                    "SNAP_PIXEL_ID":"snap-1234", "SNAP_CONVERSIONS_ACCESS_TOKEN":"secret-snap"}

    def tearDown(self):
        self.temp.cleanup()

    def signup(self, source):
        token = uuid.uuid4().hex
        self.marketing.visit({"token":token, "source":source, "campaign":"test", "content":"a",
                              "fbclid":"meta-click", "ttclid":"tik-click", "sccid":"snap-click", "path":"/chat"},
                             client_ip="192.0.2.1", user_agent="Example Browser")
        _, user_id = self.store.sign_in_verified(f"{source}@example.com")
        self.marketing.link(user_id, token)
        self.accounts.mark_verified_email(user_id, f"{source}@example.com", channel="website")
        return user_id

    async def test_each_platform_gets_correct_matching_data_and_no_email_or_search_text(self):
        for source, answer, event_name in (("meta", {"events_received":1}, "CompleteRegistration"),
                                           ("tiktok", {"code":0}, "CompleteRegistration"),
                                           ("snapchat", {"status":"VALID"}, "SIGN_UP")):
            with self.subTest(source=source):
                self.signup(source)
                exporter = MarketingExporter(self.db, "https://nextline.chat", env=self.env)
                row = exporter.claim()
                self.assertEqual((row["platform"], row["kind"]), (source,"registration"))
                client = Client(Response(200, answer))
                await exporter.send_one(client, row)
                url, request = client.calls[0]
                body = str(request["json"])
                self.assertIn(event_name, body)
                self.assertNotIn("example.com", body)
                self.assertNotIn("person@example", body)
                self.assertNotIn("VIN", body)
                if source == "meta":
                    self.assertIn("meta-click", body)
                    self.assertIn("graph.facebook.com", url)
                if source == "tiktok":
                    self.assertIn("tik-click", body)
                    self.assertIn("business-api.tiktok.com", url)
                if source == "snapchat":
                    self.assertIn("snap-click", body)
                    self.assertIn("tr.snapchat.com", url)
                with self.db.transaction() as q:
                    status = q.execute("SELECT status,last_error FROM marketing_exports WHERE event_id=?", (row["event_id"],)).fetchone()
                self.assertEqual((status["status"],status["last_error"]), ("sent",""))

    async def test_retry_uses_stable_event_id_and_does_not_log_or_store_response_secrets(self):
        self.signup("meta")
        exporter = MarketingExporter(self.db, "https://nextline.chat", env=self.env)
        row = exporter.claim()
        failed = Client(Response(503, {"error":"secret-value"}))
        await exporter.send_one(failed, row)
        with self.db.transaction() as q:
            saved = dict(q.execute("SELECT * FROM marketing_exports WHERE event_id=?", (row["event_id"],)).fetchone())
        self.assertEqual((saved["status"], saved["last_error"]), ("retry","http_503"))
        self.assertNotIn("secret", str(saved))
        retry = exporter.claim(now=datetime.now(timezone.utc) + timedelta(minutes=3))
        self.assertEqual(retry["event_id"], row["event_id"])
        succeeded = Client(Response(200, {"events_received":1}))
        await exporter.send_one(succeeded, retry)
        first_id = failed.calls[0][1]["json"]["data"][0]["event_id"]
        second_id = succeeded.calls[0][1]["json"]["data"][0]["event_id"]
        self.assertEqual(first_id, second_id)

    async def test_unconfigured_connection_never_sends_and_preserves_queue(self):
        self.signup("tiktok")
        exporter = MarketingExporter(self.db, "https://nextline.chat", env={})
        self.assertIsNone(exporter.claim())
        with self.db.transaction() as q:
            status = q.execute("SELECT status FROM marketing_exports").fetchone()["status"]
        self.assertEqual(status, "pending")
        self.assertEqual(configuration_status({}), {"meta":False,"tiktok":False,"snapchat":False})

    async def test_telegram_conversions_are_not_misreported_as_website_events(self):
        user_id = self.signup("meta")
        with self.db.transaction(write=True) as q:
            self.marketing._record(q, user_id, "first_search", "tg-first", channel="telegram", once_per_customer=True)
        with self.db.transaction() as q:
            rows = q.execute("SELECT e.kind FROM marketing_exports x JOIN marketing_events e ON e.event_id=x.event_id").fetchall()
        self.assertEqual([row["kind"] for row in rows], ["registration"])

    async def test_old_matching_data_is_removed_without_losing_campaign_totals(self):
        old = datetime.now(timezone.utc) - timedelta(days=16)
        token = uuid.uuid4().hex
        self.marketing.visit({"token":token,"source":"meta","campaign":"old","content":"a","fbclid":"old-click"},
                             client_ip="192.0.2.1",user_agent="browser",now=old)
        exporter = MarketingExporter(self.db, "https://nextline.chat", env={})
        exporter.clear_old_matching_data()
        with self.db.transaction() as q:
            row = q.execute("SELECT source,campaign,fbclid,client_ip,user_agent FROM marketing_visits WHERE campaign='old'").fetchone()
        self.assertEqual((row["source"],row["campaign"],row["fbclid"],row["client_ip"],row["user_agent"]), ("meta","old","","",""))

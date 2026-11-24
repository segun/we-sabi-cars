from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
import asyncio
import uuid

from car_finder.accounts import Accounts
from car_finder.admin_web import AdminApplication
from car_finder.database import Database
from car_finder.delivery import Delivery
from car_finder.management import Management
from car_finder.marketing import Marketing
from car_finder.service import ConversationService
from car_finder.website_store import WebsiteStore
import test_website
import test_admin_web


class MarketingTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "marketing.db")
        self.accounts = Accounts(self.db)
        self.store = WebsiteStore(self.db)
        self.management = Management(self.db)
        self.marketing = Marketing(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def visit(self, *, source="meta", variant="a", now=None):
        token = uuid.uuid4().hex
        self.marketing.visit({"token":token, "source":source, "medium":"paid_social", "campaign":"ng_launch",
                              "content":variant, "path":"/chat", "fbclid":"fbtest"},
                             client_ip="127.0.0.1", user_agent="test-browser", now=now)
        return token

    def verified_website(self, token, email="person@example.com"):
        _, user_id = self.store.sign_in_verified(email)
        self.assertTrue(self.marketing.link(user_id, token))
        self.accounts.mark_verified_email(user_id, email, channel="website")
        return user_id

    def rows(self):
        return {(row["source"], row["content"]):row for row in self.marketing.report()["rows"]}

    def test_attribution_from_visit_to_verified_signup_first_listing_and_confirmed_payment(self):
        token = self.visit()
        user_id = self.verified_website(token)
        self.assertTrue(self.accounts.reserve_result(user_id, "website:101"))
        self.store.deliver(user_id, 101, Delivery("Found a match", reservation_id="website:101",
                           listings=[{"url":"https://example.com/car/1"}]))
        self.store.deliver(user_id, 101, Delivery("Found a match", reservation_id="website:101",
                           listings=[{"url":"https://example.com/car/1"}]))
        self.management.seed_bank_details("Bank account", "")
        payment = self.management.create_payment(user_id, "tier1_monthly", "NGN", "website:payment", channel="website")
        self.management.report_payment(user_id, payment["reference"], 75000)
        self.assertEqual(self.rows()[("meta", "a")]["purchases"], 0)
        self.management.review_payment(payment["reference"], "admin", approve=True)
        self.marketing.save_spend({"date":self.marketing.report()["end"], "source":"meta", "medium":"paid_social",
            "campaign":"ng_launch", "content":"a", "currency":"NGN", "amount":"5000", "impressions":1000, "clicks":50})
        result = self.rows()[("meta", "a")]
        self.assertEqual((result["visits"], result["registrations"], result["first_searches"], result["paying_customers"], result["purchases"]), (1,1,1,1,1))
        self.assertEqual(result["revenue"], {"NGN":"75000.00"})
        self.assertEqual((result["spend"], result["impressions"], result["clicks"]), ({"NGN":"5000"}, 1000, 50))
        self.accounts.mark_verified_email(user_id, "person@example.com", channel="website")
        self.assertEqual(self.rows()[("meta", "a")]["registrations"], 1)

    def test_failed_search_and_rejected_payment_do_not_count_as_conversions(self):
        user_id = self.verified_website(self.visit())
        self.accounts.reserve_result(user_id, "website:empty")
        self.accounts.finish_result("website:empty", delivered=False)
        self.management.seed_bank_details("Bank account", "")
        payment = self.management.create_payment(user_id, "tier1_weekly", "NGN", "website:reject", channel="website")
        self.management.report_payment(user_id, payment["reference"], 25000)
        self.management.review_payment(payment["reference"], "admin", approve=False)
        result = self.rows()[("meta", "a")]
        self.assertEqual((result["first_searches"], result["purchases"]), (0,0))

    def test_linked_telegram_identity_keeps_attribution_and_does_not_count_two_signups(self):
        web = self.verified_website(self.visit(source="tiktok", variant="b"))
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.mark_verified_email(42, "person@example.com", channel="telegram")
        self.assertEqual(self.accounts.linked_account(web), 42)
        self.assertTrue(self.accounts.reserve_result(42, "telegram:101"))
        self.accounts.finish_result("telegram:101", delivered=True)
        self.accounts.finish_result("telegram:101", delivered=True)
        result = self.rows()[("tiktok", "b")]
        self.assertEqual((result["registrations"], result["first_searches"]), (1,1))

    def test_visit_is_single_owner_and_expired_visits_do_not_get_credit(self):
        now = datetime.now(timezone.utc)
        token = self.visit(now=now - timedelta(days=8))
        self.accounts.get_or_create(42, 42)
        self.assertFalse(self.marketing.link(42, token, now=now))
        token = self.visit(now=now)
        self.assertTrue(self.marketing.link(42, token, now=now))
        self.accounts.get_or_create(43, 43)
        self.assertFalse(self.marketing.link(43, token, now=now))
        with self.db.transaction(write=True) as q:
            self.marketing._record(q, 42, "first_search", "future", channel="telegram", now=now + timedelta(days=8), once_per_customer=True)
            event = q.execute("SELECT visit_hash FROM marketing_events WHERE user_id=42 AND kind='first_search'").fetchone()
        self.assertIsNone(event["visit_hash"])

    def test_last_tagged_visit_wins_for_each_conversion(self):
        first = self.visit(source="meta", variant="a")
        user_id = self.verified_website(first)
        later = self.visit(source="snapchat", variant="b")
        self.assertTrue(self.marketing.link(user_id, later))
        self.assertTrue(self.accounts.reserve_result(user_id, "website:last"))
        self.store.deliver(user_id, 123, Delivery("Found a match", reservation_id="website:last",
                           listings=[{"url":"https://example.com/car/2"}]))
        rows = self.rows()
        self.assertEqual(rows[("meta", "a")]["registrations"], 1)
        self.assertEqual(rows[("snapchat", "b")]["first_searches"], 1)

    def test_report_includes_later_conversions_for_the_selected_visit_date(self):
        yesterday = datetime.now(timezone.utc) - timedelta(days=1)
        token = self.visit(source="meta", variant="b", now=yesterday)
        self.verified_website(token)
        click_date = yesterday.astimezone(self.marketing.timezone).date().isoformat()
        result = self.marketing.report(click_date, click_date)["rows"]
        self.assertEqual((result[0]["visits"], result[0]["registrations"]), (1,1))

    def test_spend_validation_and_idempotent_replacement(self):
        item = {"date":self.marketing.report()["end"], "source":"meta", "medium":"paid_social",
                "campaign":"ng_launch", "content":"a", "currency":"NGN", "amount":"5000", "impressions":100, "clicks":5}
        self.marketing.save_spend(item)
        self.marketing.save_spend({**item, "amount":"7500", "clicks":8})
        result = self.rows()[("meta", "a")]
        self.assertEqual((result["spend"],result["clicks"]), ({"NGN":"7500"},8))
        for bad in ({**item,"amount":"-1"}, {**item,"clicks":-1}, {**item,"currency":"XTR"}, {**item,"date":"bad"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.marketing.save_spend(bad)

    def test_telegram_start_link_attribution_and_refunded_stars(self):
        token = self.visit(source="snapchat", variant="b")
        service = ConversationService(object(), accounts=self.accounts, management=self.management)
        update = {"update_id":1, "message":{"chat":{"id":42,"type":"private"},
                  "from":{"id":42},"text":"/start ad_" + token}}
        asyncio.run(service.respond(update))
        self.accounts.mark_verified_email(42, "tele@example.com", channel="telegram")
        self.assertEqual(self.rows()[("snapchat","b")]["registrations"], 1)
        self.management.save_payment_configuration({"payment_method":"stars"})
        stars = service.stars
        stars.present_terms(42)
        stars.accept_terms(42)
        invoice = stars.create_invoice(42, "tier1_weekly", "star-request")
        receipt = {"currency":"XTR", "total_amount":invoice["stars"], "invoice_payload":invoice["payload"],
                   "telegram_payment_charge_id":"star-charge"}
        stars.complete(42, receipt)
        stars.complete(42, receipt)
        self.assertEqual(self.rows()[("snapchat","b")]["revenue"], {"XTR":"1000"})
        stars.mark_refunded(42, receipt)
        self.assertEqual(self.rows()[("snapchat","b")]["revenue"], {})

    def test_existing_payer_renewal_is_revenue_not_a_new_payer(self):
        self.accounts.get_or_create(42, 42)
        self.accounts.mark_verified_email(42, "existing@example.com", channel="telegram")
        self.management.seed_bank_details("Bank account", "")
        first = self.management.create_payment(42, "tier1_weekly", "NGN", "first", channel="telegram")
        self.management.report_payment(42, first["reference"], 25000)
        self.management.review_payment(first["reference"], "admin", approve=True)
        # Simulate an older payment that predates this tracking feature.
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM marketing_events WHERE kind='purchase'")
        self.assertTrue(self.marketing.link(42, self.visit(source="meta",variant="b")))
        renewal = self.management.create_payment(42, "tier1_weekly", "NGN", "renewal", channel="telegram")
        self.management.report_payment(42, renewal["reference"], 25000)
        self.management.review_payment(renewal["reference"], "admin", approve=True)
        result = self.rows()[("meta","b")]
        self.assertEqual((result["paying_customers"],result["purchases"],result["revenue"]), (0,1,{"NGN":"25000.00"}))


class MarketingHTTPTests(TestCase):
    def setUp(self):
        self.web = test_website.WebsiteHTTPTests(methodName="runTest")
        self.web.setUp()

    def tearDown(self):
        self.web.tearDown()

    def test_website_captures_visit_before_email_verification(self):
        token = uuid.uuid4().hex
        payload = {"token":token,"source":"instagram","medium":"paid_social","campaign":"launch","content":"a"}
        self.assertEqual(self.web.request("POST", "/api/marketing/visit", payload)[0], 202)
        status, _, body = self.web.request("POST", "/api/auth/start", {"email":"ads@example.com", "name":"Ada"})
        self.assertEqual(status, 200)
        status, headers, auth = self.web.request("POST", "/api/auth/verify", {"challenge":body["challenge"], "code":self.web.codes[-1][1], "visit":token})
        self.assertEqual(status, 200)
        self.web.cookie = headers["Set-Cookie"].split(";",1)[0]
        self.web.csrf = auth["csrf"]
        result = self.web.app.marketing.report()["rows"]
        self.assertEqual([(row["source"], row["registrations"]) for row in result], [("instagram",1)])
        self.assertEqual(self.web.request("POST", "/api/marketing/link", {"visit":token}, csrf="bad")[0], 403)
        self.assertEqual(self.web.request("GET", "/assets/marketing.js")[0], 200)

    def test_admin_campaign_data_and_spend_require_authentication(self):
        admin = test_admin_web.AdminHTTPTests(methodName="runTest")
        admin.setUp()
        try:
            self.assertEqual(admin.request("GET", "/api/marketing/report")[0], 401)
            admin.login()
            self.assertEqual(admin.request("GET", "/api/marketing/report?unexpected=x")[0], 400)
            today = admin.app.marketing.report()["end"]
            payload = {"date":today,"source":"meta","medium":"paid_social","campaign":"launch","content":"a",
                       "currency":"NGN","amount":"1000","impressions":100,"clicks":5}
            self.assertEqual(admin.request("POST", "/api/marketing/spend", payload, csrf="bad")[0], 403)
            self.assertEqual(admin.request("POST", "/api/marketing/spend", payload)[0], 200)
            report = admin.request("GET", "/api/marketing/report")[2]
            self.assertEqual(report["rows"][0]["spend"], {"NGN":"1000"})
        finally:
            admin.tearDown()

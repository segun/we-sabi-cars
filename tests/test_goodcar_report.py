from payment_fixtures import Provider, seed_legacy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx2

from car_finder.accounts import Accounts
from car_finder.database import Database
from car_finder.goodcar import GoodCarClient, render_goodcar_response
from car_finder.service import ConversationService
from car_finder.telegram import split_message


VIN = "1HGCM82633A004352"


def comprehensive_response():
    return {
        "status": 200,
        "remainingBalance": 24.01,
        "content": {
            "main": {"searchDate": "November 19, 2026", "searchCriteria": f"VIN: {VIN}",
                     "vehicleDataRaw": {"year": "2003", "make": "Honda", "model": "Accord"}},
            "section_mileage": {"lastReportedMileage": "148,985", "estimatedMileage": "259,012"},
            "section_title_ownership_history": {"totalOwnersCount": 6},
            "section_title_issues": {"hasAamvaResults": True, "itemsCount": 1, "problemCheckRows": [
                {"date": "March 26, 2019", "state": "Virginia", "title": "Odometer Not Actual",
                 "description": "The odometer reading is known to be other than the true mileage."},
                {"title": "Flood Damage", "description": "No Problems Reported"},
            ]},
            "section_accidents": {"vin": VIN, "isNoHit": True,
                                  "aamvaAccidents": {"hasAamvaResults": True, "accidentsRows": []}},
            "section_junk": {"isNoHit": True, "junkAndSalvageRecords": []},
            "section_loss": {"isNoHit": True, "insurersRecords": []},
            "section_title": {"ownerships": [{}] * 7},
            "section_sales": {"salesHistoryRecords": [{"privateRawField": "x" * 5000}] * 50},
            "section_recalls": {"recallRecords": [{"details": "x" * 5000}] * 24},
            "sharableReportLink": "https://goodcar.com/share-report/example-report",
        },
    }


class GoodCarReportTests(unittest.TestCase):
    def test_live_response_shape_produces_compact_summary_with_the_issue_and_full_link(self):
        result = render_goodcar_response(VIN, comprehensive_response(), report_url="https://nextline.chat/vin-report/token")
        self.assertTrue(result.has_report)
        self.assertIn("2003 Honda Accord", result)
        self.assertIn("November 19, 2026", result)
        self.assertIn("Last title-reported mileage: 148,985 (unit not specified)", result)
        self.assertNotIn("259,012", result)  # The estimate is for similar cars, not this car's reading.
        self.assertIn("Reported owners: 6", result)
        self.assertIn("Odometer Not Actual", result)
        self.assertIn("March 26, 2019", result)
        self.assertNotIn("Flood Damage", result)  # Its row explicitly says no problems reported.
        self.assertIn("Accidents: No records returned", result)
        self.assertIn("Junk/salvage: No records returned", result)
        self.assertIn("Recall records: 24 returned; open status not confirmed", result)
        self.assertIn("https://nextline.chat/vin-report/token", result)
        self.assertNotIn("goodcar", result.lower())
        self.assertIn("Missing records do not prove a clean history", result)
        self.assertNotIn("remainingBalance", result)
        self.assertNotIn("privateRawField", result)
        self.assertLess(len(split_message(result)), 3)

    def test_missing_sections_are_not_presented_as_clear(self):
        response = {"status": 200, "content": {"section_mileage": {"lastReportedMileage": "123"}}}
        result = render_goodcar_response(VIN, response)
        self.assertIn("Title issues: Not included", result)
        self.assertIn("Accidents: Not included", result)
        self.assertIn("Junk/salvage: Not included", result)
        self.assertIn("Total loss: Not included", result)
        self.assertIn("A full report link was not available", result)
        self.assertNotIn("No records returned", result)

    def test_empty_section_placeholders_do_not_count_as_a_report(self):
        for section in ({}, {"lastReportedMileage": "No Data"}):
            result = render_goodcar_response(VIN, {"status": 200, "content": {"section_mileage": section}})
            self.assertFalse(result.has_report)
            self.assertIn("did not return vehicle history details", result)

    def test_mismatched_report_vin_is_rejected(self):
        response = comprehensive_response()
        response["content"]["section_accidents"]["vin"] = "1VXBR12EXCP901214"
        result = render_goodcar_response(VIN, response)
        self.assertFalse(result.has_report)
        self.assertIn("different VIN", result)

        response = comprehensive_response()
        response["content"]["main"]["searchCriteria"] = "VIN: 1VXBR12EXCP901214"
        self.assertFalse(render_goodcar_response(VIN, response).has_report)

    def test_untrusted_link_is_not_sent_and_all_flagged_records_are_included(self):
        response = comprehensive_response()
        content = response["content"]
        content["sharableReportLink"] = "https://goodcar.com.attacker.example/share/report"
        content["section_title_issues"]["problemCheckRows"] = [
            {"title": f"Issue {number}", "description": "Reported"} for number in range(8)
        ]
        result = render_goodcar_response(VIN, response)
        self.assertNotIn("attacker.example", result)
        self.assertIn("A full report link was not available", result)
        self.assertIn("Issue 7", result)

    def test_linked_report_shows_a_bounded_number_of_risk_records(self):
        response = comprehensive_response()
        response["content"]["section_title_issues"]["problemCheckRows"] = [
            {"title": f"Issue {number}", "description": "Reported"} for number in range(8)
        ]
        result = render_goodcar_response(VIN, response, report_url="https://nextline.chat/vin-report/token")
        self.assertIn("Issue 4", result)
        self.assertNotIn("Issue 7", result)
        self.assertIn("3 more; see the full report", result)


class GoodCarDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_response_shape_is_delivered_and_counts_toward_the_plan(self):
        def handle(request):
            return httpx2.Response(200, json=comprehensive_response())

        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "bot.db")
            accounts = Accounts(db)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            Provider(accounts).pay(42, "vin_check")
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                checker = GoodCarClient(db, "test-key", client=http)
                service = ConversationService(object(), accounts=accounts, vin_checker=checker)
                update = {"update_id": 1, "message": {"chat": {"id": 42, "type": "private"},
                          "from": {"id": 42}, "text": f"/vin {VIN}"}}
                _, delivery = await service.respond(update)
                self.assertIn("Odometer Not Actual", delivery.text)
                self.assertIn("https://nextline.chat/vin-report/", delivery.text)
                self.assertNotIn("goodcar", delivery.text.lower())
                service.finish_delivery(delivery, delivered=True)
                self.assertEqual(accounts.vin_used_today(42), 1)

    async def test_empty_report_placeholders_do_not_consume_a_paid_check(self):
        def handle(request):
            return httpx2.Response(200, json={"status": 200, "content": {"section_mileage": {}}})

        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "bot.db")
            accounts = Accounts(db)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, None)
            accounts.save_email(42, "customer@example.com")
            Provider(accounts).pay(42, "vin_check")
            async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as http:
                service = ConversationService(object(), accounts=accounts, vin_checker=GoodCarClient(db, "key", client=http))
                update = {"update_id": 2, "message": {"chat": {"id": 42, "type": "private"},
                          "from": {"id": 42}, "text": f"/vin {VIN}"}}
                _, response = await service.respond(update)
                self.assertIn("did not return vehicle history details", response)
                self.assertEqual(accounts.vin_used_today(42), 0)

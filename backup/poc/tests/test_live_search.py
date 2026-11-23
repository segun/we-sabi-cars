import json
import unittest
from types import SimpleNamespace

import httpx2 as httpx
from openai import OpenAI

from car_finder.live_search import listing_key, search_live_listings, search_site
from car_finder.matching import MatchStatus
from car_finder.models import CarListing, SearchCriteria
from car_finder.search import assess_listings


class FakeResponses:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return next(self.responses)


def response(rows, urls):
    annotations = [SimpleNamespace(type="url_citation", url=url) for url in urls]
    part = SimpleNamespace(type="output_text", annotations=annotations)
    return SimpleNamespace(
        output=[SimpleNamespace(type="message", content=[part])],
        output_text=json.dumps(rows),
    )


class LiveSearchTests(unittest.TestCase):
    def setUp(self):
        self.criteria = SearchCriteria(
            "Toyota", "Camry", 2018, 2022, 15_000_000, 80_000,
            min_price_ngn=8_000_000, condition="foreign used", transmission="automatic",
            model_aliases=("Camry XLE",),
        )
        self.row = {
            "make": "Toyota", "model": "Camry XLE", "year": 2020,
            "price_ngn": 12_000_000, "mileage_km": 60_000,
            "condition": "Foreign Used", "transmission": "automatic",
            "url": "https://www.jiji.ng/cars/camry-1?tracking=yes",
        }

    def test_live_candidates_use_shared_models_and_matcher(self):
        pending = dict(self.row, url="https://jiji.ng/cars/camry-2", mileage_km=None)
        rejected = dict(self.row, url="https://jiji.ng/cars/camry-3", price_ngn=7_000_000)
        uncited = dict(self.row, url="https://jiji.ng/cars/uncited")
        wrong_domain = dict(self.row, url="https://other.example/cars/1")
        client = SimpleNamespace(responses=FakeResponses([response(
            [self.row, pending, rejected, uncited, wrong_domain],
            ["https://jiji.ng/cars/camry-1", pending["url"], rejected["url"], wrong_domain["url"]],
        )]))

        listings = search_site("jiji.ng", self.criteria, client)
        assessments = assess_listings(self.criteria, listings)

        self.assertTrue(all(isinstance(car, CarListing) for car in listings))
        self.assertEqual([item.status for item in assessments], [
            MatchStatus.MATCH, MatchStatus.NEEDS_VERIFICATION, MatchStatus.REJECTED,
        ])
        self.assertEqual(assessments[1].missing_fields, ("mileage_km",))
        self.assertEqual(assessments[2].failed_fields, ("price_ngn",))
        sent = client.responses.calls[0]["input"]
        self.assertIn('"make": "Toyota"', sent)
        self.assertIn('"min_price_ngn": 8000000', sent)
        self.assertNotIn("GLE", sent)

    def test_duplicates_are_removed_and_failed_sites_are_reported(self):
        same_listing = dict(self.row, url="https://www.jiji.ng/cars/camry-1?other=1")
        good = response([self.row, same_listing], [self.row["url"]])
        bad = SimpleNamespace(output=[], output_text="not JSON")
        client = SimpleNamespace(responses=FakeResponses([good, bad]))

        result = search_live_listings(self.criteria, ("jiji.ng", "cars.ng"), client)

        self.assertEqual(len(result.listings), 1)
        self.assertEqual(result.completed_sites, ["jiji.ng"])
        self.assertIn("cars.ng", result.failed_sites)

    def test_consulted_listing_is_retained_for_verification_and_unknown_links_are_dropped(self):
        consulted = dict(self.row, url="https://jiji.ng/cars/consulted")
        unknown = dict(self.row, url="https://jiji.ng/cars/unsubstantiated")
        tool_result = SimpleNamespace(
            type="web_search_call",
            action=SimpleNamespace(
                type="search", sources=[SimpleNamespace(type="url", url=consulted["url"])],
            ),
        )
        result_message = response([self.row, consulted, unknown], [self.row["url"]])
        result_message.output.insert(0, tool_result)
        client = SimpleNamespace(responses=FakeResponses([result_message]))

        result = search_live_listings(self.criteria, ("jiji.ng",), client)

        self.assertEqual([item.status for item in assess_listings(self.criteria, result.listings)], [
            MatchStatus.MATCH, MatchStatus.NEEDS_VERIFICATION,
        ])
        self.assertEqual(result.site_stats["jiji.ng"].returned, 3)
        self.assertEqual(result.site_stats["jiji.ng"].sourced, 2)
        self.assertEqual(result.site_stats["jiji.ng"].uncited, 1)
        self.assertEqual(result.site_stats["jiji.ng"].missing_source, 1)
        self.assertEqual(client.responses.calls[0]["include"], ["web_search_call.action.sources"])

    def test_later_citation_confirms_duplicate_consulted_listing(self):
        first = response([self.row], [])
        first.output.insert(0, SimpleNamespace(
            type="web_search_call", action=SimpleNamespace(
                type="open_page", url=self.row["url"],
            ),
        ))
        client = SimpleNamespace(responses=FakeResponses([
            first, response([self.row], [self.row["url"]]),
        ]))
        # The same host can be searched through two configured domains.
        result = search_live_listings(self.criteria, ("jiji.ng", "www.jiji.ng"), client)
        self.assertEqual(len(result.listings), 1)
        self.assertTrue(result.listings[0].source_cited)

    def test_sdk_response_with_separate_model_trim_and_web_sources(self):
        criteria = SearchCriteria(
            "Mercedes-Benz", "GLE 450", 2021, 2025, 93_000_000, 100_000,
            condition="foreign used", transmission="automatic",
            model_aliases=("GLE 450 4MATIC",),
        )
        url = "https://jiji.ng/lekki/cars/mercedes-benz-gle-450-2021-example.html"
        rows = [{
            "make": "Mercedes-Benz", "model": "GLE-Class", "trim": "GLE 450 4MATIC",
            "year": 2021, "price_ngn": 70_000_000, "mileage_km": 61_000,
            "condition": "Foreign Used", "transmission": "Automatic", "url": url,
        }]
        sent = []

        def handle(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={
                "id": "resp_test", "object": "response", "created_at": 1,
                "model": "gpt-6.2-astra", "parallel_tool_calls": True,
                "tool_choice": "required", "tools": [], "output": [
                    {"type": "web_search_call", "id": "ws_test", "status": "completed",
                     "action": {"type": "search", "sources": [{"type": "url", "url": url}]}},
                    {"type": "message", "id": "msg_test", "role": "assistant",
                     "status": "completed", "content": [{
                         "type": "output_text", "text": json.dumps(rows), "annotations": [],
                     }]},
                ],
            })

        with httpx.Client(transport=httpx.MockTransport(handle)) as http_client:
            client = OpenAI(api_key="test", http_client=http_client, max_retries=0)
            result = search_live_listings(criteria, ("jiji.ng",), client)

        self.assertEqual(sent[0]["include"], ["web_search_call.action.sources"])
        self.assertEqual(len(result.listings), 1)
        assessment = assess_listings(criteria, result.listings)[0]
        self.assertEqual(assessment.status, MatchStatus.NEEDS_VERIFICATION)
        self.assertEqual(assessment.missing_fields, ("source citation",))

    def test_duplicate_details_are_combined_but_conflicts_need_verification(self):
        incomplete = dict(self.row, mileage_km=None)
        conflicting = dict(self.row, price_ngn=13_000_000)
        client = SimpleNamespace(responses=FakeResponses([response(
            [incomplete, self.row, conflicting], [self.row["url"]],
        )]))
        result = search_live_listings(self.criteria, ("jiji.ng",), client)
        self.assertEqual(len(result.listings), 1)
        assessment = assess_listings(self.criteria, result.listings)[0]
        self.assertEqual(assessment.listing.mileage_km, 60_000)
        self.assertEqual(assessment.status, MatchStatus.NEEDS_VERIFICATION)
        self.assertEqual(assessment.missing_fields, ("price_ngn",))

    def test_listing_key_requires_the_expected_domain_and_listing_path(self):
        self.assertEqual(
            listing_key("https://www.jiji.ng/a/car?utm=x", "jiji.ng"),
            listing_key("https://jiji.ng/a/car", "jiji.ng"),
        )
        for url in (
            "https://jiji.ng/", "https://fakejiji.ng/a", "https://jiji.ng.evil.example/a",
            "https://user@jiji.ng/a", "https://jiji.ng:invalid/a", "javascript:alert(1)",
        ):
            with self.subTest(url=url):
                self.assertIsNone(listing_key(url, "jiji.ng"))

    def test_invalid_domains_are_rejected(self):
        with self.assertRaises(ValueError):
            search_live_listings(self.criteria, ("jiji.ng/path",), client=object())


if __name__ == "__main__":
    unittest.main()

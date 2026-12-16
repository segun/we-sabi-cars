import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.accounts import Accounts
from car_finder.agent import CarFinderAgent, SearchAnswer
from car_finder.database import Database
from car_finder.delivery import Delivery
from car_finder.search_blacklist import SearchBlacklist, blocked_host
from car_finder.search_flow import SearchInterpretation
from car_finder.service import ConversationService
from car_finder.website_store import WebsiteStore
from test_market_search import ScriptedModel, candidate, market


class SearchBlacklistStoreTests(unittest.TestCase):
    def test_normalizes_persists_and_matches_domain_boundaries(self):
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            admin, worker = SearchBlacklist(db), SearchBlacklist(db)
            self.assertEqual(admin.save(["https://WWW.Example.com/listing", "example.com", "cars.example.org"]),
                             ["example.com", "cars.example.org"])
            self.assertEqual(worker.sites(), ["example.com", "cars.example.org"])
            for host in ("example.com", "www.example.com", "sub.example.com", "cars.example.org"):
                self.assertTrue(blocked_host(host, worker.sites()), host)
            for host in ("notexample.com", "example.com.attacker.org", "example.org"):
                self.assertFalse(blocked_host(host, worker.sites()), host)
            with self.assertRaises(ValueError):
                admin.save(["good.example", "http://user@example.com"])
            self.assertEqual(worker.sites(), ["example.com", "cars.example.org"])
            admin.save([])
            self.assertEqual(worker.sites(), [])

    def test_new_block_applies_before_queued_delivery_and_releases_allowance(self):
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            accounts = Accounts(db)
            accounts.get_or_create(42, 42)
            self.assertTrue(accounts.reserve_result(42, "telegram:99"))
            service = ConversationService(None, accounts=accounts)
            url = "https://dealer.example.com/car/123"
            pending = Delivery("A match: " + url, reservation_id="telegram:99", listings=[{"url": url}])
            self.assertEqual(service.check_blacklisted_delivery(42, pending), pending)
            SearchBlacklist(db).save(["example.com"])
            checked = service.check_blacklisted_delivery(42, pending)
            self.assertNotIn(url, checked.text)
            self.assertIn("unavailable", checked.text)
            self.assertIsNone(checked.reservation_id)
            with db.transaction() as q:
                self.assertIsNone(q.execute("SELECT request_id FROM result_reservations WHERE request_id=?",
                                            ("telegram:99",)).fetchone())


class SearchBlacklistAgentTests(unittest.IsolatedAsyncioTestCase):
    async def test_manual_and_scheduled_search_filter_before_delivery(self):
        for channel, scheduled in (("telegram", False), ("telegram", True), ("website", False), ("website", True)):
            with self.subTest(channel=channel, scheduled=scheduled), TemporaryDirectory() as directory:
                db = Database(Path(directory) / "test.db")
                accounts = Accounts(db)
                if channel == "website":
                    _, user_id = WebsiteStore(db).sign_in_verified("customer@example.com", "Customer")
                else:
                    user_id = 42
                    accounts.get_or_create(user_id, user_id)
                finder = CarFinderAgent(db.target, "test", database=db)
                finder.preferences.add_location(user_id, market())
                finder.preferences.set_default_location(user_id, finder.preferences.locations(user_id)[0]["location_key"])
                # A change made by an admin process after the worker starts is picked up on the next run.
                SearchBlacklist(db).save(["autotrader.ca"])
                interpreted = SearchInterpretation(intent="new_search", make="Toyota", model="RAV4",
                    market=market(), location_in_latest_message=True, site_action="unrestricted", sites=[])
                finder.criteria_agent.model = ScriptedModel([(interpreted, [], [])])
                blocked = "https://www.autotrader.ca/car/blocked"
                subdomain = "https://dealer.autotrader.ca/car/blocked"
                allowed = "https://www.cargurus.ca/car/allowed"
                contaminated = candidate("https://www.cargurus.ca/car/contaminated")
                contaminated.details.append("See https://autotrader.ca/ for details")
                first = SearchAnswer(kind="results", message="", listings=[candidate(url) for url in (blocked, subdomain, allowed)] + [contaminated])
                none = SearchAnswer(kind="no_results", message="", listings=[])
                finder.agent.model = search = ScriptedModel([(first, ["https://www.cargurus.ca/search"], []),
                                                              (none, [], []), (none, [], [])])
                result = await finder.run(user_id, user_id, "Find a Toyota RAV4 in Canada across sites",
                                          session_key="daily" if scheduled else None)
                self.assertEqual((result.outcome, result.result_count), ("results", 1))
                self.assertIn(allowed, result.text)
                self.assertNotIn(blocked, result.text)
                self.assertNotIn(subdomain, result.text)
                self.assertEqual(len(search.inputs), 1)
                self.assertIn('Administrator policy:', search.instructions[0])
                self.assertIn('"autotrader.ca"', search.instructions[0])
                self.assertIn('"never_use_sites": ["autotrader.ca"]', json.dumps(search.inputs[0], ensure_ascii=False).replace('\\"', '"'))
                self.assertEqual(result.listings, [{"url": allowed, "vin": ""}])

    async def test_selected_blocked_sites_do_not_broaden_the_search(self):
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            Accounts(db).get_or_create(42, 42)
            finder = CarFinderAgent(db.target, "test", database=db)
            finder.blacklist.save(["autotrader.ca"])
            interpretation = SearchInterpretation(intent="new_search", make="Toyota", model="RAV4",
                market=market(), location_in_latest_message=True, site_action="specified", sites=["autotrader.ca"])
            finder.criteria_agent.model = ScriptedModel([(interpretation, [], [])])
            finder.agent.model = search = ScriptedModel([])
            result = await finder.run(42, 42, "Find a Toyota RAV4 in Canada on autotrader.ca", session_key="daily")
            self.assertEqual(result.outcome, "no_results")
            self.assertIn("selected sites are unavailable", result.text)
            self.assertEqual(search.inputs, [])

    async def test_blocked_selected_site_is_removed_from_mixed_site_search(self):
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "test.db")
            Accounts(db).get_or_create(42, 42)
            finder = CarFinderAgent(db.target, "test", database=db)
            finder.blacklist.save(["autotrader.ca"])
            interpretation = SearchInterpretation(intent="new_search", make="Toyota", model="RAV4", market=market(),
                location_in_latest_message=True, site_action="specified", sites=["autotrader.ca", "cargurus.ca"])
            finder.criteria_agent.model = ScriptedModel([(interpretation, [], [])])
            url = "https://www.cargurus.ca/car/allowed"
            answer = SearchAnswer(kind="results", message="", listings=[candidate(url)])
            none = SearchAnswer(kind="no_results", message="", listings=[])
            finder.agent.model = search = ScriptedModel([(answer, [url], []), (none, [], []), (none, [], [])])
            result = await finder.run(42, 42, "Find a Toyota RAV4 in Canada on autotrader.ca, cargurus.ca", session_key="daily")
            self.assertEqual(result.result_count, 1)
            self.assertIn("Sites: cargurus.ca", result.text)
            self.assertIn('"search_only_sites": ["cargurus.ca"]', str(search.inputs[0]))
            self.assertEqual(search.tool_snapshots[0][0].filters.allowed_domains, ["cargurus.ca"])

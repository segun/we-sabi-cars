from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
import unittest

from car_finder.accounts import Accounts
from car_finder.database import Database
from car_finder.markets import SearchMarket
from car_finder.search_flow import SearchFlow
from car_finder.search_preferences import SearchContext, SearchPreferences
from car_finder.service import ConversationService
from car_finder.website_store import WebsiteStore


def place(label, country, city=None):
    return SearchMarket(scope="market", user_location=label, country_code=country,
                        city=city, region=None, restricted_sites=[])


def update(number, user, text, channel):
    return {"update_id": number, "_channel": channel, "message": {
        "chat": {"id": user, "type": "private"}, "from": {"id": user}, "text": text,
    }}


class SharedSearchPreferencesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Database(Path(self.temp.name) / "test.db")
        self.accounts = Accounts(self.database)
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olu")
        self.accounts.save_email(42, "olu@example.com")
        self.store = WebsiteStore(self.database)
        token = self.store.register("Olu", "olu@example.com", "password-123")
        self.website = self.store.session(token)["user_id"]
        self.preferences = SearchPreferences(self.database)
        self.service = ConversationService(SimpleNamespace(preferences=self.preferences), accounts=self.accounts)

    def verify_and_link(self):
        self.assertIsNone(self.accounts.mark_verified_email(42, "olu@example.com", channel="telegram"))
        self.assertIsNone(self.accounts.mark_verified_email(self.website, "olu@example.com", channel="website"))
        self.assertEqual(self.accounts.linked_account(self.website), 42)

    async def test_verified_link_merges_existing_preferences_and_changes_sync_both_ways(self):
        p, web = self.preferences, self.website
        p.add_location(42, place("Lagos, Nigeria", "NG", "Lagos"))
        p.set_default_location(42, p.locations(42)[0]["location_key"])
        p.add_location(web, place("Toronto, Canada", "CA", "Toronto"))
        p.set_default_location(web, p.locations(web)[0]["location_key"])
        p.add_sites(42, ["cars.com", "autotrader.com"])
        p.set_selected_default_sites(42, ["cars.com"])
        p.add_sites(web, ["cargurus.com", "cars.com"])
        p.set_default_sites(web, True)
        p.save_context(42, SearchContext(make="Toyota"))
        p.save_context(web, SearchContext(make="Honda"))

        self.verify_and_link()
        self.assertEqual({row["label"] for row in p.locations(web)}, {"Lagos, Nigeria", "Toronto, Canada"})
        self.assertEqual(p.default_location(web).user_location, "Lagos, Nigeria")
        self.assertEqual(set(p.sites(42)), {"cars.com", "autotrader.com", "cargurus.com"})
        self.assertEqual(p.default_sites(web), ["cars.com"])
        self.assertEqual(p.context(42).make, "Toyota")
        self.assertEqual(p.context(web).make, "Honda")

        _, changed = await self.service.respond(update(1, web, "/locations default Toronto, Canada", "website"))
        self.assertIn("now your default", changed)
        self.assertEqual(p.default_location(42).user_location, "Toronto, Canada")
        _, changed = await self.service.respond(update(2, 42, "/sites default cargurus.com", "telegram"))
        self.assertIn("default search sites", changed)
        self.assertEqual(p.default_sites(web), ["cargurus.com"])
        _, changed = await self.service.respond(update(3, web, "/sites remove cargurus.com, autotrader.com", "website"))
        self.assertIn("Removed", changed)
        self.assertEqual(p.sites(42), ["cars.com"])
        self.assertEqual(p.default_sites(42), [])
        p.clear_context(web)
        self.assertIsNone(p.context(web).make)
        self.assertEqual(p.context(42).make, "Toyota")

    async def test_existing_link_without_merge_marker_preserves_website_defaults(self):
        p, web = self.preferences, self.website
        p.add_sites(42, ["cars.com"])
        p.add_sites(web, ["cargurus.com"])
        p.set_default_sites(web, True)
        p.add_location(web, place("Canada", "CA"))
        p.set_default_location(web, p.locations(web)[0]["location_key"])
        with self.database.transaction(write=True) as q:
            q.execute("INSERT INTO customer_identity_links(website_user_id, telegram_user_id, linked_at) VALUES (?, ?, ?)",
                      (web, 42, datetime.now(timezone.utc).isoformat()))

        self.assertEqual(p.default_location(42).user_location, "Canada")
        self.assertEqual(p.default_sites(42), ["cargurus.com"])
        self.assertEqual(set(p.sites(web)), {"cars.com", "cargurus.com"})
        p.add_sites(42, ["autotrader.com"])
        self.assertEqual(p.default_sites(web), ["cargurus.com"])
        p.set_default_sites(web, False)
        self.assertEqual(p.default_sites(42), [])
        self.assertEqual(p.default_sites(web), [])  # a later read must not restore the old default
        with self.database.transaction() as q:
            self.assertIsNone(q.execute("SELECT user_id FROM customer_search_sites WHERE user_id=?", (web,)).fetchone())

    async def test_unverified_accounts_remain_separate_and_scheduled_runs_see_shared_defaults(self):
        p, web = self.preferences, self.website
        p.add_sites(42, ["cars.com"])
        p.set_default_sites(42, True)
        self.assertEqual(p.sites(web), [])
        self.verify_and_link()
        self.assertEqual(p.default_sites(web), ["cars.com"])
        p.add_sites(web, ["cargurus.com"])
        p.set_selected_default_sites(web, ["cargurus.com"])
        context = SearchContext(make="Toyota", model="Camry", market=place("USA", "US").model_dump())
        self.assertIsNone(SearchFlow(p).advance(42, context, scheduled=True))
        self.assertEqual(context.sites, ["cargurus.com"])

    async def test_simultaneous_first_reads_merge_existing_lists_once(self):
        p, web = self.preferences, self.website
        p.add_sites(42, ["cars.com"])
        p.add_sites(web, ["cargurus.com"])
        self.verify_and_link()
        barrier = Barrier(2)

        def read(user_id):
            barrier.wait(timeout=5)
            return set(p.sites(user_id))

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(read, user_id) for user_id in (42, web)]
            results = [future.result(timeout=10) for future in futures]
        self.assertEqual(results, [{"cars.com", "cargurus.com"}] * 2)
        with self.database.transaction() as q:
            self.assertEqual(q.execute("SELECT COUNT(*) AS total FROM customer_search_shared").fetchone()["total"], 1)


if __name__ == "__main__":
    unittest.main()

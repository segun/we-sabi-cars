from payment_fixtures import Provider, seed_legacy
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import sqlite3
import unittest
import uuid

from car_finder import migrate
from car_finder.accounts import Accounts
from car_finder.analytics import AgentUsage, Analytics, RunUsage, combine_agent_usage
from car_finder.config import AgentModels
from car_finder.database import Database
from car_finder.email_otp import EmailOTP
from car_finder.goodcar import GoodCarRequests
from car_finder.listing_history import ListingHistory, listing_fingerprints
from car_finder.management import Management
from car_finder.model_settings import AgentModelStore
from car_finder.plans import PLANS, plan_expiry
from car_finder.schedules import Schedules
from car_finder.search_blacklist import SearchBlacklist
from car_finder.search_preferences import SearchPreferences
from car_finder.storage import Inbox
from car_finder.vin import VinReportIds
from car_finder.website_store import WebsiteStore


def initialize_sqlite(database):
    """Use the real SQLite schemas to exercise the migration's copy list."""
    inbox = Inbox(Path(database.target))
    inbox.close()
    Accounts(database)
    WebsiteStore(database)
    Analytics(database)
    Schedules(database)
    SearchPreferences(database)
    SearchBlacklist(database)
    Management(database)
    AgentModelStore(database)
    VinReportIds(database)
    GoodCarRequests(database)
    EmailOTP(database, "test-secret-" * 5, sender=lambda *args: None)
    with database.transaction(write=True) as q:
        q.execute("CREATE TABLE IF NOT EXISTS agent_sessions (session_id TEXT PRIMARY KEY, created_at TEXT, updated_at TEXT)")
        q.execute("CREATE TABLE IF NOT EXISTS agent_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, message_data TEXT, created_at TEXT)")


class SQLiteMigrationTests(unittest.TestCase):
    def test_copies_upgraded_periods_and_their_vin_usage(self):
        with TemporaryDirectory() as tmp:
            source_path, target_path = Path(tmp) / "source.db", Path(tmp) / "target.db"
            source = Database(source_path)
            initialize_sqlite(source)
            accounts = Accounts(source)
            accounts.get_or_create(42, 42)
            expiry = datetime.now(timezone.utc) + timedelta(days=15)
            seed_legacy(accounts, 42, "tier1_monthly", expiry)
            seed_legacy(accounts, 42, "tier1_monthly", plan_expiry(PLANS["tier1_monthly"], expiry))
            self.assertTrue(accounts.reserve_vin(42, "before-upgrade"))
            accounts.finish_vin("before-upgrade", delivered=True)
            provider = Provider(accounts)
            provider.pay(42, "tier2_monthly")
            provider.pay(42, "vin_check")
            expiry_after_upgrade = accounts.get(42).plan_expires_at

            target = Database(target_path)
            class FakeMySQLTarget:
                mysql = True
                def transaction(self, **kwargs): return target.transaction(**kwargs)
            settings = SimpleNamespace(database_url="mysql://test@localhost/nextline", database_path=None,
                                       mysql_ssl_ca=None, timezone="Africa/Lagos", vin_report_reuse_days=30)
            with patch.object(migrate, "load_dotenv"), patch.object(migrate.Settings, "from_env", return_value=settings), \
                 patch.object(migrate, "Database", return_value=FakeMySQLTarget()), \
                 patch.object(migrate, "initialize_schema", side_effect=lambda *args, **kwargs: initialize_sqlite(target)), \
                 patch("sys.argv", ["migrate", "--source", str(source_path)]), redirect_stdout(StringIO()):
                self.assertEqual(migrate.main(), 0)

            migrated = Accounts(target)
            self.assertEqual(migrated.get(42).plan.code, "tier2_monthly")
            self.assertEqual(migrated.get(42).plan_expires_at, expiry_after_upgrade)
            self.assertEqual(migrated.vin_used_in_allowance(42), 1)
            self.assertEqual([period["plan_code"] for period in migrated.upcoming_periods(42)], ["tier2_monthly"])
            with target.transaction() as q:
                for table in ("subscription_period_replacements", "subscription_segment_vin_carries", "bachs_orders", "bachs_events", "vin_credits"):
                    self.assertGreater(q.execute(f"SELECT COUNT(*) AS total FROM {table}").fetchone()["total"], 0)

    def test_copies_subscription_linked_identity_and_website_history(self):
        with TemporaryDirectory() as tmp:
            source_path, target_path = Path(tmp) / "source.db", Path(tmp) / "target.db"
            source = Database(source_path)
            initialize_sqlite(source)
            accounts, store = Accounts(source), WebsiteStore(source)
            accounts.get_or_create(42, 42)
            accounts.save_name(42, "Olu")
            accounts.save_email(42, "olu@example.com")
            expiry = datetime.now(timezone.utc) + timedelta(days=15)
            seed_legacy(accounts, 42, "tier2_monthly", expiry)
            self.assertTrue(accounts.reserve_vin(42, "before-migration"))
            accounts.finish_vin("before-migration", delivered=True)
            renewed_expiry = plan_expiry(PLANS["tier2_monthly"], expiry)
            seed_legacy(accounts, 42, "tier2_monthly", renewed_expiry)
            accounts.mark_verified_email(42, "olu@example.com", channel="telegram")
            recorded = combine_agent_usage((AgentUsage("Criteria", "gpt-6-luna", 1,
                                                     RunUsage(100, 0, 0, 10, 0, Decimal("0.000015"))),))
            Analytics(source).record(42, "telegram:test", "unused", "results", recorded)
            AgentModelStore(source).save({"search": "gpt-6-luna"})
            SearchBlacklist(source).save(["blocked.example"])
            token, website_id = store.sign_in_verified("olu@example.com", "Olu")
            accounts.mark_verified_email(website_id, "olu@example.com", channel="website")
            handoff = store.issue_payment_handoff(42)
            preferences = SearchPreferences(source)
            preferences.add_sites(42, ["cars.com", "cargurus.com"])
            preferences.set_selected_default_sites(website_id, ["cars.com"])
            ListingHistory(source).record(42, [{"url": "https://cars.com/car/one"}])
            ListingHistory(source).record(42, [{"url": "https://cars.com/car/two", "vin": "1HGCM82633A000001"}])
            ListingHistory(source).record(42, [{"url": "https://cars.com/car/two", "vin": "1HGCM82633A000001"}],
                                          scheduled=True)
            store.enqueue(website_id, "Find a Toyota", str(uuid.uuid4()))
            otp = EmailOTP(source, "test-secret-" * 5, sender=lambda *args: None)
            challenge = otp.issue("website", "other@example.com")
            for _ in range(2):
                with self.assertRaisesRegex(ValueError, "Incorrect code"):
                    otp.verify(challenge, "invalid", purpose="website")

            target = Database(target_path)
            class FakeMySQLTarget:
                mysql = True
                def transaction(self, **kwargs): return target.transaction(**kwargs)
            fake = FakeMySQLTarget()
            settings = SimpleNamespace(database_url="mysql://test@localhost/nextline", database_path=None,
                                       mysql_ssl_ca=None, timezone="Africa/Lagos", vin_report_reuse_days=30)
            with patch.object(migrate, "load_dotenv"), patch.object(migrate.Settings, "from_env", return_value=settings), \
                 patch.object(migrate, "Database", return_value=fake), \
                 patch.object(migrate, "initialize_schema", side_effect=lambda *args, **kwargs: initialize_sqlite(target)), \
                 patch("sys.argv", ["migrate", "--source", str(source_path)]), redirect_stdout(StringIO()):
                self.assertEqual(migrate.main(), 0)
                with self.assertRaisesRegex(ValueError, "not empty"):
                    migrate.main()

            migrated_accounts, migrated_store = Accounts(target), WebsiteStore(target)
            self.assertEqual(migrated_accounts.get(website_id).plan.code, "tier2_monthly")
            self.assertEqual(migrated_accounts.get(website_id).plan_expires_at, renewed_expiry)
            self.assertEqual(migrated_accounts.vin_allowance_status(website_id), (1, expiry))
            self.assertEqual(migrated_accounts.vin_allowance_status(42, expiry), (0, renewed_expiry))
            self.assertEqual(migrated_accounts.linked_account(website_id), 42)
            self.assertTrue(migrated_accounts.email_verified(website_id, "olu@example.com"))
            self.assertEqual(migrated_store.session(token)["user_id"], website_id)
            self.assertEqual(migrated_store.consume_payment_handoff(handoff)["telegram_user_id"], 42)
            self.assertEqual(migrated_store.messages(website_id)[0][0]["text"], "Find a Toyota")
            migrated_preferences = SearchPreferences(target)
            self.assertEqual(migrated_preferences.sites(website_id), ["cars.com", "cargurus.com"])
            self.assertEqual(migrated_preferences.default_sites(website_id), ["cars.com"])
            self.assertTrue(listing_fingerprints("https://cars.com/car/one") <=
                            ListingHistory(target).snapshot(website_id)[0])
            self.assertEqual(ListingHistory(target).recent_identifiers(website_id),
                             (["1HGCM82633A000001"], ["https://cars.com/car/one"]))
            self.assertEqual(ListingHistory(target).recent_identifiers(website_id, scheduled=True),
                             (["1HGCM82633A000001"], []))
            migrated_usage = Analytics(target).agent_breakdown()
            self.assertEqual((migrated_usage[0]["agent"], migrated_usage[0]["model"], migrated_usage[0]["input_tokens"]),
                             ("Criteria", "gpt-6-luna", 100))
            self.assertEqual(AgentModelStore(target).resolve(AgentModels()).search, "gpt-6-luna")
            self.assertEqual(SearchBlacklist(target).sites(), ["blocked.example"])
            migrated_otp = EmailOTP(target, otp.secret, sender=lambda *args: None)
            with self.assertRaisesRegex(ValueError, "Try again in 5 minutes"):
                migrated_otp.verify(challenge, "invalid", purpose="website")
            with target.transaction() as q:
                self.assertEqual(q.execute("SELECT COUNT(*) AS total FROM email_otp_challenges").fetchone()["total"], 1)
                self.assertEqual(q.execute("SELECT COUNT(*) AS total FROM subscription_period_starts").fetchone()["total"], 2)
            _, next_id = migrated_store.sign_in_verified("another@example.com", "Ada")
            self.assertNotEqual(next_id, website_id)
            source_connection = sqlite3.connect(source_path)
            try:
                self.assertEqual(source_connection.execute("SELECT COUNT(*) FROM customers").fetchone()[0], 2)
            finally:
                source_connection.close()


if __name__ == "__main__":
    unittest.main()

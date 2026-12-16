"""Create the application's MySQL schema without running the bot or web servers."""

import os
import sys

from dotenv import load_dotenv

from car_finder.accounts import Accounts
from car_finder.app_logging import LogStore
from car_finder.analytics import Analytics
from car_finder.config import Settings
from car_finder.database import Database
from car_finder.email_otp import EmailOTP
from car_finder.goodcar import GoodCarRequests
from car_finder.listing_history import ListingHistory
from car_finder.management import Management
from car_finder.model_settings import AgentModelStore
from car_finder.mysql_storage import initialize_agent_tables, initialize_inbox_tables
from car_finder.schedules import Schedules
from car_finder.search_blacklist import SearchBlacklist
from car_finder.search_preferences import SearchPreferences
from car_finder.vin import VinReportIds
from car_finder.website_store import WebsiteStore


def initialize_schema(database: Database, *, timezone_name: str = "Africa/Lagos", reuse_days: int = 30) -> None:
    if not database.mysql:
        raise ValueError("Configure a MySQL database before initializing the production schema")
    initialize_inbox_tables(database)
    initialize_agent_tables(database)
    LogStore(database)
    Accounts(database, timezone_name)
    WebsiteStore(database)
    EmailOTP.from_env(database)
    Analytics(database)
    Schedules(database, timezone_name)
    ListingHistory(database)
    SearchPreferences(database)
    SearchBlacklist(database)
    Management(database)
    AgentModelStore(database)
    VinReportIds(database, reuse_days)
    GoodCarRequests(database)


def main() -> int:
    load_dotenv()
    env = dict(os.environ)
    # Schema creation does not call Telegram or OpenAI.
    env["TELEGRAM_BOT_TOKEN"] = env.get("TELEGRAM_BOT_TOKEN") or "unused"
    env["OPENAI_API_KEY"] = env.get("OPENAI_API_KEY") or "unused"
    try:
        settings = Settings.from_env(env)
        database = Database(settings.database_url or settings.database_path, mysql_ssl_ca=settings.mysql_ssl_ca)
        initialize_schema(database, timezone_name=settings.timezone, reuse_days=settings.vin_report_reuse_days)
    except Exception as exc:
        # Database errors can contain connection details; do not print credentials.
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        detail = f", MySQL code {code}" if code is not None else ""
        print(f"MySQL schema initialization failed ({type(exc).__name__}{detail}). Check database access and configuration.", file=sys.stderr)
        return 1
    print("MySQL application schema is ready. Existing records were not deleted.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

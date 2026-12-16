"""Run the shared chat worker and optional Telegram poller."""

import asyncio
import logging
import sys

from dotenv import load_dotenv
from agents import set_default_openai_key

from car_finder.agent import CarFinderAgent
from car_finder.app_logging import configure_logging, error_details
from car_finder.accounts import Accounts
from car_finder.analytics import Analytics
from car_finder.config import Settings
from car_finder.database import Database
from car_finder.email_otp import EmailOTP
from car_finder.goodcar import GoodCarClient
from car_finder.management import Management
from car_finder.marketing_exports import MarketingExporter
from car_finder.model_settings import AgentModelStore
from car_finder.schedules import Schedules
from car_finder.service import ConversationService, run_bot
from car_finder.storage import Inbox
from car_finder.telegram import TelegramClient, TelegramError
from car_finder.vin import VinAuditClient
from car_finder.website_store import WebsiteStore


async def serve(settings: Settings) -> None:
    set_default_openai_key(settings.openai_api_key, use_for_tracing=False)
    database = Database(settings.database_url or settings.database_path, mysql_ssl_ca=settings.mysql_ssl_ca)
    log_handler = configure_logging(database, "bot")
    try:
        await _serve_with_database(settings, database)
    except Exception as exc:
        logging.getLogger(__name__).error("Bot service stopped (%s)", type(exc).__name__, extra={"details": error_details(exc)})
        raise
    finally:
        logging.getLogger().removeHandler(log_handler)
        log_handler.close()


async def _serve_with_database(settings: Settings, database: Database) -> None:
    if database.mysql:
        from car_finder.mysql_storage import MySQLInbox, initialize_agent_tables
        inbox = MySQLInbox(database)
        initialize_agent_tables(database)
    else:
        inbox = Inbox(settings.database_path)
    bot = TelegramClient(settings.telegram_token)
    accounts = Accounts(database, settings.timezone)
    website_store = WebsiteStore(database)
    analytics = Analytics(database)
    schedules = Schedules(database, settings.timezone, require_verified_email=True)
    management = Management(database)
    agent = CarFinderAgent(str(settings.database_path), settings.model, database=database,
                           models=settings.agent_models, model_store=AgentModelStore(database))
    vin_checker = (GoodCarClient(database, settings.goodcar_api_key,
                                 website_public_url=settings.website_public_url) if settings.goodcar_api_key else
                   VinAuditClient(database, settings.vinaudit_api_key, settings.vinaudit_username,
                                  settings.vinaudit_password, test_mode=settings.vinaudit_test_mode,
                                  reuse_days=settings.vin_report_reuse_days) if settings.vinaudit_api_key else None)
    service = ConversationService(agent, settings.allowed_user_ids, accounts, analytics, schedules, management, vin_checker,
                                  otp=EmailOTP.from_env(database), website_store=website_store,
                                  website_public_url=settings.website_public_url)
    marketing_task = asyncio.create_task(MarketingExporter(database, settings.website_public_url).run())
    try:
        if settings.telegram_polling_enabled:
            logging.getLogger(__name__).info("Car Finder is listening for Telegram messages")
        else:
            logging.getLogger(__name__).info("Car Finder is running chat workers with Telegram polling disabled")
        await run_bot(inbox, service, bot, settings.workers, schedules, website_store,
                      poll_telegram=settings.telegram_polling_enabled)
    finally:
        marketing_task.cancel()
        await asyncio.gather(marketing_task, return_exceptions=True)
        if vin_checker:
            await vin_checker.close()
        await bot.close()
        inbox.close()


def main() -> int:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Telegram puts its token in the request URL; never log HTTP request URLs.
    for name in ("httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        settings = Settings.from_env()
        asyncio.run(serve(settings))
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except TelegramError as exc:
        print(f"Telegram could not start polling: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

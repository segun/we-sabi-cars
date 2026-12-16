"""Local operator commands for subscription grants and usage reporting."""

import argparse
from datetime import datetime, timedelta, timezone
import os

from dotenv import load_dotenv

from car_finder.accounts import Accounts
from car_finder.analytics import Analytics
from car_finder.database import Database
from car_finder.plans import PLANS, plan_expiry


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Manage Car Finder accounts and review usage.")
    sub = parser.add_subparsers(dest="command", required=True)
    grant = sub.add_parser("grant", help="Manually grant a plan; this does not charge the user")
    grant.add_argument("user_id", type=int, help="Telegram user ID, shown by /profile")
    grant.add_argument("plan", choices=tuple(PLANS))
    grant.add_argument("--days", type=int, help="Override the plan's default duration")
    report = sub.add_parser("report", help="Summarize agent usage and estimated API cost")
    report.add_argument("--days", type=int, default=30)
    args = parser.parse_args()

    from car_finder.config import Settings
    # Admin commands do not require Telegram or OpenAI keys.
    env = dict(os.environ)
    if not env.get("TELEGRAM_BOT_TOKEN"):
        env["TELEGRAM_BOT_TOKEN"] = "unused"
    if not env.get("OPENAI_API_KEY"):
        env["OPENAI_API_KEY"] = "unused"
    settings = Settings.from_env(env)
    db = Database(settings.database_url or settings.database_path, mysql_ssl_ca=settings.mysql_ssl_ca)
    if args.command == "grant":
        if args.days is not None and args.days <= 0:
            parser.error("--days must be positive")
        plan = PLANS[args.plan]
        now = datetime.now(timezone.utc)
        expires = now + timedelta(days=args.days) if args.days is not None else plan_expiry(plan, now)
        result = Accounts(db).set_plan(args.user_id, plan.code, expires, source="manual admin grant",
                                       extend_by_plan=args.days is None)
        if result["kind"] == "queued":
            print(f"Queued {plan.name} for Telegram user {args.user_id}: {result['starts_at']} to {result['expires_at']}.")
        else:
            print(f"Granted {plan.name} to Telegram user {args.user_id}. "
                  + (f"Expires {result['expires_at']}." if result["expires_at"] else "No expiry."))
        print("No payment was collected by this command.")
        return 0
    if args.days <= 0:
        parser.error("--days must be positive")
    Accounts(db, settings.timezone)
    report_data = Analytics(db).report(args.days)
    print(f"Usage over the last {args.days} days")
    for name, value in report_data.items():
        print(f"{name.replace('_', ' ').title()}: {value}")
    print("Estimated costs exclude infrastructure and payment fees; reconcile with provider billing.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Copy the previous SQLite bot state to an empty MySQL database."""

import argparse
import os
from pathlib import Path
import sqlite3

from dotenv import load_dotenv

from car_finder.config import Settings
from car_finder.database import Database
from car_finder.init_db import initialize_schema


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Copy SQLite conversations and inbox state to an empty MySQL database.")
    parser.add_argument("--source", default="var/car-finder.sqlite3")
    args = parser.parse_args()
    path = Path(args.source).expanduser().resolve()
    if not path.is_file():
        parser.error("SQLite source file does not exist")
    env = dict(os.environ)
    if not env.get("TELEGRAM_BOT_TOKEN"):
        env["TELEGRAM_BOT_TOKEN"] = "unused"
    if not env.get("OPENAI_API_KEY"):
        env["OPENAI_API_KEY"] = "unused"
    settings = Settings.from_env(env)
    target = Database(settings.database_url or settings.database_path, mysql_ssl_ca=settings.mysql_ssl_ca)
    if not target.mysql:
        parser.error("Configure DATABASE_URL or MYSQL_HOST for the MySQL target")
    initialize_schema(target, timezone_name=settings.timezone, reuse_days=settings.vin_report_reuse_days)

    source = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    copied = {}
    try:
        source.execute("BEGIN")
        tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with target.transaction(write=True) as q:
            for table in ("telegram_inbox", "agent_sessions", "agent_messages", "bot_state", "customers",
                          "result_reservations", "vin_reservations", "subscription_changes", "subscription_period_starts", "usage_events", "schedules", "customer_sent_listings",
                          "schedule_drafts", "schedule_requests", "customer_blocks", "admin_actions",
                          "customer_registration_origins",
                          "customer_channels", "website_sequence", "website_accounts", "website_sessions", "website_payment_handoffs", "website_messages",
                          "customer_identity_links", "verified_customer_emails", "verified_telegram_emails",
                          "email_otp_challenges", "email_otp_guard",
                          "customer_search_locations", "customer_search_sites", "customer_search_settings", "customer_search_default_sites", "customer_search_guard", "customer_search_shared", "customer_search_context",
                          "payment_settings", "payment_requests", "star_invoices", "star_payments", "star_purchase_terms", "support_messages", "usage_searches",
                          "usage_active_searches", "usage_attributions", "usage_agent_components", "agent_model_settings", "vin_report_ids", "goodcar_vin_requests",
                          "marketing_visits", "marketing_registration_candidates", "marketing_events", "marketing_spend", "marketing_exports"):
                count = q.execute(f"SELECT COUNT(*) AS total FROM {table}").fetchone()["total"]
                if count:
                    raise ValueError(f"Target {table} is not empty; migration stopped without copying")
            specifications = (
                ("bot_state", ("key", "value")),
                ("telegram_inbox", ("update_id", "conversation", "payload", "state", "answer", "next_part")),
                ("agent_sessions", ("session_id", "created_at", "updated_at")),
                ("agent_messages", ("id", "session_id", "message_data", "created_at")),
                ("customers", ("user_id", "chat_id", "full_name", "email", "registration_state", "plan_code",
                               "plan_expires_at", "has_car_context", "awaiting_clarification", "created_at")),
                ("result_reservations", ("request_id", "user_id", "local_day", "status", "created_at")),
                ("vin_reservations", ("request_id", "user_id", "local_day", "status", "created_at")),
                ("subscription_changes", ("change_id", "user_id", "plan_code", "expires_at", "recorded_at", "source")),
                ("subscription_period_starts", ("change_id", "starts_at")),
                ("usage_events", ("event_id", "user_id", "request_id", "occurred_at", "model", "outcome",
                                  "input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens",
                                  "web_search_calls", "estimated_usd")),
                ("schedules", ("schedule_id", "user_id", "chat_id", "local_time", "timezone_name",
                               "criteria", "enabled", "last_run_day", "created_at")),
                ("customer_sent_listings", ("user_id", "fingerprint", "listing_url", "delivered_at")),
                ("schedule_drafts", ("user_id", "updated_at", "needs_meridiem")),
                ("schedule_requests", ("request_id", "user_id", "schedule_id")),
                ("customer_blocks", ("user_id", "blocked_at")),
                ("customer_registration_origins", ("user_id", "first_update_id")),
                ("customer_channels", ("user_id", "channel")),
                ("website_sequence", ("id",)),
                ("website_accounts", ("email_key", "user_id", "password_hash")),
                ("website_sessions", ("token_hash", "user_id", "created_at", "expires_at")),
                ("website_payment_handoffs", ("token_hash", "telegram_user_id", "email_key", "created_at", "expires_at")),
                ("website_messages", ("message_id", "user_id", "role", "content", "created_at")),
                ("customer_identity_links", ("website_user_id", "telegram_user_id", "linked_at")),
                ("verified_customer_emails", ("user_id", "email_key", "verified_at")),
                ("verified_telegram_emails", ("email_key", "user_id")),
                ("email_otp_challenges", ("challenge_id", "purpose", "user_id", "email_key", "display_name", "code_hash",
                                          "created_at", "expires_at", "attempts", "consumed_at")),
                ("email_otp_guard", ("email_key",)),
                ("customer_search_locations", ("user_id", "location_key", "label", "market_json", "is_default", "created_at")),
                ("customer_search_sites", ("user_id", "site", "created_at")),
                ("customer_search_settings", ("user_id", "use_default_sites")),
                ("customer_search_default_sites", ("user_id", "site")),
                ("customer_search_guard", ("user_id",)),
                ("customer_search_shared", ("website_user_id", "telegram_user_id")),
                ("customer_search_context", ("user_id", "context_json")),
                ("admin_actions", ("action_id", "user_id", "action", "actor", "details", "created_at")),
                ("payment_settings", ("setting_key", "setting_value")),
                ("payment_requests", ("reference", "user_id", "request_id", "plan_code", "currency",
                                      "expected_amount", "bank_details", "claimed_amount", "status", "created_at",
                                      "reported_at", "reviewed_at", "reviewed_by")),
                ("star_invoices", ("payload", "request_id", "user_id", "plan_code", "stars", "created_at")),
                ("star_payments", ("charge_id", "invoice_payload", "user_id", "plan_code", "currency", "stars",
                                   "status", "issue", "expires_at", "created_at", "refunded_at")),
                ("star_purchase_terms", ("user_id", "version", "presented_at", "accepted_at")),
                ("support_messages", ("message_id", "user_id", "request_id", "direction", "body", "status",
                                      "created_at", "read_at", "error_code")),
                ("usage_searches", ("search_id", "user_id", "kind", "schedule_id", "scheduled_day", "summary",
                                    "started_at", "ended_at")),
                ("usage_active_searches", ("user_id", "kind", "search_id")),
                ("usage_attributions", ("event_id", "search_id")),
                ("usage_agent_components", ("event_id", "agent", "model", "calls", "input_tokens",
                                            "cached_input_tokens", "cache_write_tokens", "output_tokens",
                                            "web_search_calls", "estimated_usd")),
                ("agent_model_settings", ("role", "model", "updated_at")),
                ("vin_report_ids", ("vin", "mode", "report_id", "created_at", "completed")),
                ("goodcar_vin_requests", ("request_id", "vin", "status", "response", "created_at")),
                ("marketing_visits", ("visit_hash", "user_id", "source", "medium", "campaign", "content", "landed_at", "landing_path", "fbclid", "ttclid", "sccid", "client_ip", "user_agent")),
                ("marketing_registration_candidates", ("user_id",)),
                ("marketing_events", ("event_id", "user_id", "kind", "channel", "occurred_at", "visit_hash", "currency", "amount", "reversed")),
                ("marketing_spend", ("spend_id", "spend_date", "source", "medium", "campaign", "content", "currency", "amount", "impressions", "clicks", "updated_at")),
                ("marketing_exports", ("event_id", "platform", "status", "attempts", "next_attempt_at", "lease_until", "last_error", "updated_at")),
            )
            for table, columns in specifications:
                if table not in tables:
                    continue
                if table == "schedule_drafts":
                    existing_columns = {row["name"] for row in source.execute("PRAGMA table_info(schedule_drafts)")}
                    columns = tuple(column for column in columns if column in existing_columns)
                rows = source.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchall()
                names = ", ".join(f"`{column}`" for column in columns)
                placeholders = ", ".join("?" for _ in columns)
                for row in rows:
                    q.execute(f"INSERT INTO {table} ({names}) VALUES ({placeholders})", tuple(row[column] for column in columns))
                copied[table] = len(rows)
    finally:
        source.close()
    print("Copied SQLite state to MySQL:")
    for table, count in copied.items():
        print(f"  {table}: {count}")
    print("The SQLite source was left unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

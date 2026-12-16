"""Telegram conversation handling and background workers."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import logging
import re
import time
from weakref import WeakValueDictionary
from typing import Any

from car_finder.accounts import Accounts, is_greeting, valid_email
from car_finder.agent import (AgentAuthenticationError, AgentExecutionError, AgentReply, CarFinderAgent, incomplete_search_message,
                              no_new_results_message, no_new_scheduled_results_message)
from car_finder.app_logging import TRACE, error_details, reset_log_context, set_log_context
from car_finder.analytics import Analytics, RunUsage
from car_finder.delivery import Delivery, retain_listings
from car_finder.goodcar import GoodCarClient
from car_finder.listing_history import ListingHistory, listing_fingerprints, listing_url_key
from car_finder.login_attempts import LoginDenied
from car_finder.management import Management
from car_finder.plans import PLANS
from car_finder.report_proxy import rewrite_report_links
from car_finder.schedules import Schedules
from car_finder.search_blacklist import SearchBlacklist, blocked_host, contains_blocked_url
from car_finder.storage import Inbox, elapsed_since_enqueue_ms
from car_finder.telegram import TelegramClient, TelegramError, listing_message, split_message
from car_finder.vin import VinAuditClient, VinCheckError, normalize_vin
from car_finder.topics import (OUT_OF_SCOPE, ambiguous_schedule_time, explicit_schedule_time, is_car_related,
                               is_schedule_followup, is_schedule_request, may_be_car_related, unsupported_schedule)

log = logging.getLogger(__name__)

WELCOME = (
    "Hi! Tell me the make and model of the car and where you want to buy it. "
    "You can also include a budget, other preferences, or particular sites.\n\n"
    "For example: Find a 2021 GLE 450 in the USA on cars.com, up to $50,000.\n\n"
    "You can send follow-up changes in this chat. Use /new to start a fresh search or /help for help."
)
HELP = (
    "Describe the car's make, model, and search location. Budget, year, mileage, condition, "
    "transmission, and preferred websites are optional. For example: Find a Toyota Camry "
    "in the USA on cars.com, cargurus.com.\n\n"
    "/new — clear this chat's search history\n"
    "/locations — view and manage saved search locations\n"
    "Examples: /locations default Lagos, Nigeria · /locations default off · /locations remove 1\n"
    "/sites — view and manage saved search websites\n"
    "Examples: /sites add cars.com, cargurus.com · /sites default 1,2\n"
    "/sites default all · /sites default off · /sites remove 1,2\n\n"
    "/profile — view your account\n"
    "/editprofile — update your name or email\n"
    "/plans or /pay — open your account on the website\n"
    "/vin VIN — check a vehicle's history\n"
    "Example: /vin 1VXBR12EXCP901214\n\n"
    "/admin — message the administrator\n"
    "Example: /admin I need help with my account\n\n"
    "/schedule — set a daily search (Tier 2/3)\n"
    "Example: /schedule 07:00 | Find a 2021 GLE 450 in Lagos under ₦90m\n"
    "Or say: Send me this search every day at 7am.\n\n"
    "/schedules — list your scheduled searches\n"
    "/resume_schedule — continue a saved schedule after upgrading\n"
    "/unschedule ID — remove a search using its ID from /schedules\n"
    "Example: /unschedule abc123def456\n"
    "/cancel — cancel a schedule setup in progress\n"
    "/help — show this message"
)
FAILURE = "Sorry, I couldn't complete that search just now. Please try again."
SEARCH_UNAVAILABLE = "Car searches are temporarily unavailable. Please contact /admin if this continues."
SCHEDULE_FAILURE = "I couldn't save your schedule. No new search was scheduled. Please contact /admin if this continues."


def _address(name: str | None, message: str) -> str:
    return f"{name},\n{message}" if name else message


def _format_expiry(value: str | datetime, zone) -> str:
    expiry = datetime.fromisoformat(value) if isinstance(value, str) else value
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    return expiry.astimezone(zone).strftime("%d %b %Y at %H:%M %Z")


def message_details(update: dict[str, Any]) -> tuple[int, int, str | None] | None:
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat, sender = message.get("chat") or {}, message.get("from") or {}
    if chat.get("type") != "private" or type(chat.get("id")) is not int or type(sender.get("id")) is not int:
        return None
    text = message.get("text")
    return chat["id"], sender["id"], text if isinstance(text, str) else None


class ConversationService:
    def __init__(self, agent: CarFinderAgent, allowed_user_ids: frozenset[int] = frozenset(),
                 accounts: Accounts | None = None, analytics: Analytics | None = None,
                 schedules: Schedules | None = None, management: Management | None = None,
                 vin_checker: GoodCarClient | VinAuditClient | None = None, otp=None,
                 website_store=None, website_public_url: str = "https://nextline.chat"):
        self.agent = agent
        self.allowed_user_ids = allowed_user_ids
        self.accounts = accounts
        self.analytics = analytics
        self.schedules = schedules
        self.management = management
        self.vin_checker = vin_checker
        self.otp = otp
        self.website_store = website_store
        from car_finder.config import website_public_origin
        self.website_public_url = website_public_origin(website_public_url)
        self.listing_history = ListingHistory(accounts.db) if accounts else None
        self.search_blacklist = SearchBlacklist(accounts.db) if accounts else None
        self._delivery_locks = WeakValueDictionary()

    def delivery_lock(self, user_id: int) -> asyncio.Lock:
        owner = self.listing_history.owner(user_id) if self.listing_history else user_id
        lock = self._delivery_locks.get(owner)
        if lock is None:
            lock = asyncio.Lock()
            self._delivery_locks[owner] = lock
        return lock

    def check_listing_delivery(self, user_id: int, delivery: Delivery) -> Delivery:
        """Recheck a prepared listing reply against deliveries since its search."""
        if not delivery.reservation_id or not delivery.listings:
            return delivery
        seen = self.listing_history.snapshot(user_id, scheduled=delivery.scheduled)[0] if self.listing_history else set()
        keys: set[str] = set()
        valid_size = 1 <= len(delivery.listings) <= PLANS["free"].listings_per_result
        fresh = []
        for index, listing in enumerate(delivery.listings):
            identity = listing_fingerprints(listing.get("url"), listing.get("vin"))
            if identity and not identity & (seen | keys) and listing.get("url", "") in delivery.text:
                fresh.append(index)
            keys.update(identity)
        if valid_size and len(fresh) == len(delivery.listings):
            return delivery
        if valid_size and fresh:
            retained = retain_listings(delivery, fresh)
            if retained is not None:
                log.info("Previously delivered listings removed from prepared reply", extra={"details": {
                    "original_count": len(delivery.listings), "remaining_count": len(fresh)}})
                return retained
        log.info("Prepared listing reply had no safely deliverable new results", extra={"details": {
            "original_count": len(delivery.listings), "new_candidates": len(fresh)}})
        self.finish_delivery(delivery, delivered=False)
        account = self.accounts.get(user_id) if self.accounts else None
        message = ("Scheduled search:\n" + no_new_scheduled_results_message()
                   if delivery.scheduled else no_new_results_message())
        return Delivery(_address(account.full_name if account else None, message), scheduled=delivery.scheduled)

    def check_blacklisted_delivery(self, user_id: int, delivery: Delivery) -> Delivery:
        """Do not deliver a queued result after its source has been blocked."""
        if not self.search_blacklist or not delivery.reservation_id:
            return delivery
        sites = self.search_blacklist.sites()
        if not sites:
            return delivery
        urls = [item.get("url") for item in delivery.listings if isinstance(item, dict)]
        # Older queued searches did not always record structured listing URLs.
        if not contains_blocked_url(delivery.text, sites) and not any(
                blocked_host(key[0], sites) for url in urls if (key := listing_url_key(url))):
            return delivery
        self.finish_delivery(delivery, delivered=False)
        account = self.accounts.get(user_id) if self.accounts else None
        message = "Some search sites became unavailable before delivery. Please try again with different sites."
        if delivery.scheduled:
            message = "Scheduled search:\nSome search sites became unavailable. I'll search again at the next scheduled time."
        return Delivery(_address(account.full_name if account else None, message), scheduled=delivery.scheduled)

    def _payment_options_message(self, user_id: int, channel: str) -> str:
        if channel == "website":
            return "Choose a search plan or a VIN check with /pay"
        if self.website_store:
            try:
                token = self.website_store.issue_payment_handoff(user_id)
                return (f"Continue on the website\n{self.website_public_url}/chat#pay={token}\n\n"
                        "This personal sign-in link works once and expires in 10 minutes. "
                        "Please don't share it. Send /pay for a new link.")
            except ValueError as exc:
                return str(exc)
            except Exception as exc:
                log.warning("Could not create website link (%s)", type(exc).__name__)
        return "The website link is temporarily unavailable. Please contact /admin."

    def _schedule_upgrade_message(self, user_id: int, channel: str) -> str:
        return ("Your current plan doesn’t include scheduled searches.\n\n"
                "When scheduling is available, send /resume_schedule to continue your saved search.\n\n"
                + self._payment_options_message(user_id, channel))

    async def _locations_message(self, user_id: int, argument: str, request_id: str) -> str:
        from car_finder.markets import valid_market

        preferences = getattr(self.agent, "preferences", None)
        if not preferences:
            return "Saved locations are not available right now."
        rows = preferences.locations(user_id)
        parts = argument.split(maxsplit=1)
        if parts:
            action = parts[0].casefold()
            value = parts[1].strip() if len(parts) > 1 else ""
            if action == "default" and value.casefold() in {"off", "clear", "none"}:
                preferences.set_default_location(user_id, None)
                return "Your default location has been cleared. Your saved locations are still available with /locations."
            if action == "add" and value:
                needle = " ".join(value.casefold().split())
                existing = next((item for item in rows if " ".join(item["label"].casefold().split()) == needle), None)
                if existing:
                    return f"{existing['label']} is already saved. Use /locations to manage your locations."
            if action in {"default", "remove"} and value:
                if re.fullmatch(r"[0-9]+", value):
                    index = int(value) - 1
                    row = rows[index] if 0 <= index < len(rows) else None
                else:
                    needle = " ".join(value.casefold().split())
                    row = next((item for item in rows if " ".join(item["label"].casefold().split()) == needle), None)
                if not row:
                    if action == "remove" or re.fullmatch(r"[0-9]+", value):
                        return "That saved location was not found. Use /locations to see the list."
                elif action == "default":
                    if not preferences.set_default_location(user_id, row["location_key"]):
                        return "That saved location was not found. Use /locations to see the list."
                    return f"{row['label']} is now your default search location."
                elif not preferences.remove_location(user_id, row["location_key"]):
                    return "That saved location was not found. Use /locations to see the list."
                elif row:
                    return f"Removed {row['label']} from your saved locations."
            if action in {"add", "default"} and value:
                if len(value) > 200:
                    return "Please enter a location of at most 200 characters."
                worldwide = value.casefold() in {"worldwide", "anywhere", "global"}
                try:
                    interpreted = await self.agent.interpret_location(value)
                except Exception as exc:
                    if self.analytics:
                        usage = exc.usage if isinstance(exc, AgentExecutionError) else RunUsage()
                        self.analytics.record(user_id, request_id, self.agent.model, "error", usage)
                    if not isinstance(exc, AgentExecutionError):
                        log.error("Location preference interpretation failed (%s)", type(exc).__name__)
                    return SEARCH_UNAVAILABLE if isinstance(exc, AgentAuthenticationError) else FAILURE
                if self.analytics:
                    self.analytics.record(user_id, request_id, self.agent.model, "preference_location", interpreted.usage)
                market = interpreted.interpretation.market
                if market:
                    market = market.model_copy(update={"user_location": " ".join(value.split()),
                        "country_code": market.country_code.upper() if market.country_code else None,
                        "restricted_sites": []})
                if (not market or not valid_market(market, [value]) or
                    (worldwide and market.scope != "worldwide") or
                    (not worldwide and (market.scope != "market" or not market.country_code))):
                    return "Please include an unambiguous country, for example: /locations default Lagos, Nigeria."
                preferences.add_location(user_id, market)
                if action == "default":
                    row = next((row for row in preferences.locations(user_id)
                                if row["label"].casefold() == market.user_location.casefold()), None)
                    if not row or not preferences.set_default_location(user_id, row["location_key"]):
                        return "Your saved locations changed. Please try setting the default again."
                    return f"{row['label']} is now your default search location."
                return f"Saved {market.user_location}. Use /locations default {market.user_location} to make it your default."
            return ("Use /locations, /locations add Lagos, Nigeria, /locations default 1, "
                    "/locations default off, or /locations remove 1. "
                    "You can also use the saved location's name instead of its number.")
        if not rows:
            return ("You have no saved search locations yet. Add one with /locations add Lagos, Nigeria, "
                    "or set it directly with /locations default Lagos, Nigeria.")
        lines = ["Your saved search locations:"]
        lines.extend(f"{index}. {row['label']}" + (" (default)" if row["is_default"] else "")
                     for index, row in enumerate(rows, 1))
        lines.append("Add a location: /locations add Lagos, Nigeria\n"
                     "Set or change the default: /locations default 1\n"
                     "Clear the default: /locations default off\n"
                     "Remove a location: /locations remove 1\n"
                     "You can also set a new default directly: /locations default Toronto, Canada.")
        return "\n".join(lines)

    def _sites_message(self, user_id: int, argument: str) -> str:
        from car_finder.search_preferences import normalize_site, parse_site_list

        preferences = getattr(self.agent, "preferences", None)
        if not preferences:
            return "Saved sites are not available right now."
        sites = preferences.sites(user_id)
        parts = argument.split(maxsplit=1)
        action = parts[0].casefold() if parts else ""
        value = parts[1].strip() if len(parts) > 1 else ""
        if action == "add":
            additions = parse_site_list(value)
            if not additions:
                return "Use /sites add cars.com, cargurus.com with valid domains separated by commas."
            preferences.add_sites(user_id, additions)
            return "Saved sites: " + ", ".join(additions) + ". Use /sites to manage your list."
        if action == "default" and value.casefold() in {"on", "all", "off", "clear", "none"}:
            enabled = value.casefold() in {"on", "all"}
            if not preferences.set_default_sites(user_id, enabled):
                return "Save at least one site first with /sites add cars.com."
            return ("All your saved sites will now be used by default, including sites you add later." if enabled else
                    "Your saved sites are no longer the default. I'll ask whether to use them for future searches.")
        if action in {"default", "remove"} and value:
            if action == "remove" and value.casefold() == "all":
                chosen = sites
            else:
                chosen = []
                tokens = [part for part in re.split(r"[\s,]+", value) if part]
                if not tokens or len(tokens) > 30:
                    return "Enter up to 30 saved site numbers or domains. Use /sites to see the list."
                for token in tokens:
                    if re.fullmatch(r"[0-9]+", token):
                        index = int(token) - 1
                        site = sites[index] if 0 <= index < len(sites) else None
                    else:
                        site = normalize_site(token)
                    if not site or site not in sites:
                        return f"I couldn't find the saved site '{token}'. Nothing was changed. Use /sites to see the list."
                    if site not in chosen:
                        chosen.append(site)
            if not chosen:
                return "You have no saved sites to remove."
            if action == "default":
                if not preferences.set_selected_default_sites(user_id, chosen):
                    return "The saved sites changed. Nothing was changed; use /sites to see the current list."
                return "Your default search sites are now: " + ", ".join(chosen) + ". Your other sites remain saved."
            if not preferences.remove_sites(user_id, chosen):
                return "The saved sites changed. Nothing was removed; use /sites to see the current list."
            return "Removed from your saved sites: " + ", ".join(chosen) + "."
        if argument:
            return ("Use /sites, /sites add cars.com, cargurus.com, /sites default 1,2, "
                    "/sites default all, /sites default off, or /sites remove 1,2.")
        if not sites:
            return "You have no saved sites yet. Add some with /sites add cars.com, cargurus.com."
        defaults = preferences.default_sites(user_id)
        lines = ["Your saved search sites:"]
        lines.extend(f"{index}. {site}" + (" (default)" if site in defaults else "")
                     for index, site in enumerate(sites, 1))
        lines.append("Default sites: " + (", ".join(defaults) if defaults else "off"))
        lines.append("Add: /sites add cars.com, cargurus.com\n"
                     "Choose defaults: /sites default 1,2\n"
                     "Use all saved sites: /sites default all\n"
                     "Clear defaults: /sites default off\n"
                     "Remove one or more: /sites remove 1,2\n"
                     "Remove all: /sites remove all\n"
                     "You can use saved domains instead of numbers. Defaults apply to new searches.")
        return "\n".join(lines)

    @staticmethod
    def _schedule_confirmation(name: str | None, schedule: dict) -> str:
        return _address(name, f"Daily search scheduled for {schedule['local_time']} {schedule['timezone_name']}.\n"
                        f"Search: {schedule['criteria']}\nID: {schedule['schedule_id']}. "
                        "Use /schedules to manage it.")

    async def _ask_schedule_question(self, account, chat_id: int, message: str,
                                     *, needs_meridiem: bool | None = None) -> str:
        self.schedules.set_draft(account.user_id, needs_meridiem=needs_meridiem)
        record = getattr(self.agent, "record_schedule_clarification", None)
        if record:
            try:
                await record(chat_id, account.user_id, message)
            except Exception as exc:
                log.warning("Could not save a schedule question (%s)", type(exc).__name__)
        return _address(account.full_name, message)

    async def _schedule_from_chat(self, account, chat_id: int, text: str, request_id: str,
                                  *, direct_schedule: tuple[str, str] | None = None,
                                  channel: str = "telegram") -> str:
        name, user_id = account.full_name, account.user_id
        if not account.plan.scheduled_searches:
            if self.schedules:
                self.schedules.save_upgrade_request(user_id, request_id, text)
            return _address(name, self._schedule_upgrade_message(user_id, channel))
        if not self.schedules:
            return _address(name, "Scheduled searches are not configured yet.")
        existing = self.schedules.for_request(user_id, request_id)
        if existing:
            self.schedules.clear_draft(user_id)
            if self.analytics:
                self.analytics.tracking.clear_active(user_id, "schedule_setup", schedule_id=existing["schedule_id"])
            return self._schedule_confirmation(name, existing)
        usage_search_id = (self.analytics.tracking.active(
            user_id, "schedule_setup", text, reuse=self.schedules.has_draft(user_id),
        ) if self.analytics else None)
        previous_ambiguity = self.schedules.draft_needs_meridiem(user_id)
        needs_meridiem = not direct_schedule and (
            ambiguous_schedule_time(text) or (previous_ambiguity and not explicit_schedule_time(text))
        )
        try:
            result = await self.agent.interpret_schedule(chat_id, user_id, text)
        except Exception as exc:
            if self.analytics:
                usage = exc.usage if isinstance(exc, AgentExecutionError) else RunUsage()
                self.analytics.record(user_id, request_id, self.agent.model, "error", usage, search_id=usage_search_id)
            if not isinstance(exc, AgentExecutionError):
                log.error("Schedule interpretation failed (%s)", type(exc).__name__)
            return _address(name, SCHEDULE_FAILURE)
        interpretation = result.interpretation
        if self.analytics:
            self.analytics.record(user_id, request_id, self.agent.model, "schedule_" + interpretation.action,
                                  result.usage, search_id=usage_search_id)
        if interpretation.action == "out_of_scope":
            if self.analytics and not self.schedules.has_draft(user_id):
                self.analytics.tracking.clear_active(user_id, "schedule_setup")
            return _address(name, OUT_OF_SCOPE)
        if interpretation.action in {"information", "unsupported"}:
            self.schedules.clear_draft(user_id)
            if self.analytics:
                self.analytics.tracking.clear_active(user_id, "schedule_setup")
            if interpretation.action == "unsupported":
                return _address(name, "I can currently schedule one car search every day at a chosen time. "
                                "Weekly, weekday-only and delayed-start schedules aren't supported yet.")
            return _address(name, "You can say, ‘Send me this search every day at 7am.’ "
                            f"The default time zone is {self.schedules.timezone_name}. "
                            "Scheduled searches are available on Tier 2 and Tier 3.")
        if interpretation.action == "clarification":
            self.schedules.set_draft(user_id, needs_meridiem=needs_meridiem)
            if is_car_related(text, has_car_context=account.has_car_context):
                self.accounts.set_context(user_id, has_car_context=True, awaiting_clarification=False)
            return _address(name, interpretation.message.strip() or "What car should I search for, and at what time each day?")
        if needs_meridiem:
            return await self._ask_schedule_question(account, chat_id, "Is that time AM or PM?", needs_meridiem=True)
        if interpretation.frequency != "daily":
            return await self._ask_schedule_question(account, chat_id, "Should I run this car search every day?",
                                                     needs_meridiem=False)
        criteria = (interpretation.criteria or "").strip()
        if not criteria or not may_be_car_related(criteria):
            return await self._ask_schedule_question(account, chat_id, "What car and search criteria should I use for the daily search?",
                                                     needs_meridiem=False)
        if direct_schedule:
            criteria = direct_schedule[1]
        local_time = direct_schedule[0] if direct_schedule else (interpretation.local_time or "").strip()
        try:
            from datetime import datetime
            local_time = datetime.strptime(local_time, "%H:%M").strftime("%H:%M")
        except ValueError:
            return await self._ask_schedule_question(account, chat_id, "What time should I run the search each day? Please include AM or PM.",
                                                     needs_meridiem=False)
        zone = (self.schedules.timezone_name if direct_schedule else
                (interpretation.timezone_name or self.schedules.timezone_name).strip())
        current_account = self.accounts.get(user_id)
        if not current_account:
            return _address(name, "Your account could not be found. Please contact /admin.")
        if not current_account.plan.scheduled_searches:
            return _address(name, self._schedule_upgrade_message(user_id, channel))
        try:
            schedule_id = self.schedules.add(user_id, chat_id, local_time, criteria,
                                             timezone_name=zone, request_id=request_id)
        except ValueError as exc:
            return await self._ask_schedule_question(account, chat_id, str(exc), needs_meridiem=False)
        self.schedules.clear_draft(user_id)
        if self.analytics:
            self.analytics.tracking.clear_active(user_id, "schedule_setup", schedule_id=schedule_id)
        self.accounts.set_context(user_id, has_car_context=True, awaiting_clarification=False)
        return self._schedule_confirmation(name, {
            "schedule_id": schedule_id, "local_time": local_time, "timezone_name": zone, "criteria": criteria,
        })

    async def respond(self, update: dict[str, Any]) -> tuple[int, str] | None:
        details = message_details(update)
        if details is None:
            return None
        chat_id, user_id, text = details
        message = update["message"]
        channel = "website" if update.get("_channel") == "website" else "telegram"
        request_id = f"{channel}:{update['update_id']}"
        log.debug("Customer update received", extra={"details": {"channel": channel,
            "scheduled": bool(update.get("_scheduled")), "has_text": bool(text)}})
        if "successful_payment" in message or "refunded_payment" in message:
            return None
        if channel == "telegram" and self.allowed_user_ids and user_id not in self.allowed_user_ids:
            return chat_id, "This bot is not available to this account."
        if not text or not text.strip():
            return chat_id, "Please send your car search as a text message."
        text = text.strip()
        command = text.split(maxsplit=1)[0].split("@", 1)[0].casefold()
        log.debug("Customer update routed", extra={"details": {
            "kind": "command" if command.startswith("/") else "message",
            "command": command if command.startswith("/") and re.fullmatch(r"/[a-z_]{1,32}", command) else None}})
        account, created = (self.accounts.get_or_create_with_status(user_id, chat_id, update_id=update.get("update_id"))
                            if self.accounts else (None, False))
        if account and channel == "telegram" and command == "/start":
            parts = text.split(maxsplit=1)
            if len(parts) == 2 and parts[1].startswith("ad_"):
                self.accounts.marketing.link(user_id, parts[1][3:])
        if account and self.otp:
            purpose = "website_profile" if channel == "website" else "telegram"

            async def send_code(address: str) -> tuple[int, str]:
                try:
                    _, warning = await asyncio.to_thread(self.otp.issue_with_warning, purpose, address, user_id=user_id)
                    warning = warning or "Five consecutive incorrect codes will permanently lock your account."
                    self.accounts.begin_email_verification(user_id)
                    return chat_id, _address(account.full_name, f"We sent a six-digit verification code to {address}. "
                        "Enter the code here to continue. It expires in 10 minutes. "
                        f"{warning} "
                        "Send /resend for a new code or /changeemail to use a different address.")
                except ValueError as exc:
                    return chat_id, _address(account.full_name, str(exc))

            if account.registration_state == "email_code":
                if command == "/changeemail":
                    self.accounts.request_email(user_id)
                    return chat_id, _address(account.full_name, "What email address would you like to use?")
                pending = self.otp.latest_for_user(purpose, user_id)
                if command == "/resend":
                    if not pending:
                        self.accounts.request_email(user_id)
                        return chat_id, _address(account.full_name, "Please enter your email address for a new code.")
                    return await send_code(pending["email_key"])
                if not pending:
                    self.accounts.request_email(user_id)
                    return chat_id, _address(account.full_name, "Your verification code has expired. Please enter your email address again.")
                try:
                    proof = self.otp.verify(pending["challenge_id"], text.strip(), purpose=purpose, user_id=user_id)
                    note = self.accounts.mark_verified_email(user_id, proof["email_key"], channel=channel)
                except LoginDenied as exc:
                    return chat_id, _address(account.full_name, str(exc))
                except ValueError as exc:
                    return chat_id, _address(account.full_name, str(exc) + " Send /resend for a new code or /changeemail.")
                linked = self.accounts.linked_account(user_id) is not None
                message = "Email verified. " + ("Your Telegram and website accounts now share your subscription. " if linked else "")
                if note:
                    message += note + " "
                return chat_id, _address(account.full_name, message + "What car are you looking for?")
            if (account.registration_state == "complete" and valid_email(account.email or "") and
                not self.accounts.email_verified(user_id, account.email)):
                return await send_code(account.email)
        # Previously registered customers may have skipped their email. Collect
        # it before continuing their next conversation, without resetting plans.
        if account and account.registration_state == "complete" and not valid_email(account.email or ""):
            if valid_email(text):
                if self.otp:
                    return await send_code(text)
                self.accounts.save_email(user_id, text)
                return chat_id, _address(account.full_name, "Email saved. What car are you looking for?")
            return chat_id, _address(account.full_name, "Please enter your email address to continue.")
        if account and account.registration_state != "complete":
            if created and command not in {"/start", "/help", "/skip"}:
                return chat_id, "Welcome to Car Finder! What is your full name? You can send /skip."
            if command in {"/start", "/help"}:
                if account.registration_state == "name":
                    return chat_id, "Welcome to Car Finder! What is your full name? You can send /skip."
                return chat_id, _address(account.full_name, "What is your email address? It is required to continue.")
            if account.registration_state == "name":
                name = account.full_name if command == "/skip" else text
                if command != "/skip" and (name.startswith("/") or not 2 <= len(name) <= 200 or is_greeting(name)):
                    return chat_id, "Please enter your full name, or send /skip."
                self.accounts.save_name(user_id, name)
                return chat_id, _address(name, "What is your email address? It is required to continue.")
            # During profile editing /skip keeps an existing email, never removes it.
            email = account.email if command == "/skip" and valid_email(account.email or "") else text
            if not valid_email(email or ""):
                return chat_id, _address(account.full_name, "Please enter a valid email address to continue.")
            if self.otp and not self.accounts.email_verified(user_id, email):
                return await send_code(email)
            try:
                self.accounts.save_email(user_id, email)
            except ValueError as exc:
                return chat_id, _address(account.full_name, str(exc))
            return chat_id, _address(account.full_name, "Registration complete!\n\n" + WELCOME)
        if command == "/paysupport" and (not self.management or not text.partition(" ")[2].strip()):
            message = "Send /admin followed by your question to contact support."
            if account and not self.accounts.is_blocked(user_id):
                message += "\n\n" + self._payment_options_message(user_id, channel)
            return chat_id, _address(account.full_name if account else None, message)
        if account and command in {"/admin", "/paysupport"} and self.management:
            body = text.partition(" ")[2].strip()
            if len(body) >= 2 and body[0] == body[-1] and body[0] in {"'", '"'}:
                body = body[1:-1].strip()
            try:
                self.management.receive_message(user_id, body, request_id)
            except ValueError as exc:
                return chat_id, _address(account.full_name, str(exc) + ". Example: /admin I need help with my account")
            message = "Your message has been sent to the administrator."
            return chat_id, _address(account.full_name, message)
        if account and self.accounts.is_blocked(user_id):
            if update.get("_scheduled"):
                return None
            return chat_id, "Your account is blocked. You can contact the administrator with /admin followed by your message."
        name = account.full_name if account else None
        if command == "/start":
            return chat_id, _address(name, WELCOME)
        if command == "/help":
            return chat_id, _address(name, HELP)
        if command == "/locations" and account:
            arguments = text.split(maxsplit=1)
            message = await self._locations_message(user_id, arguments[1] if len(arguments) > 1 else "", request_id)
            return chat_id, _address(name, message)
        if command == "/sites" and account:
            arguments = text.split(maxsplit=1)
            return chat_id, _address(name, self._sites_message(user_id, arguments[1] if len(arguments) > 1 else ""))
        if account and (command in {"/plans", "/pay", "/paid", "/terms", "/agree_terms", "/stars"}
                        or command.startswith(("/pay_", "/stars_"))):
            return chat_id, _address(name, self._payment_options_message(user_id, channel))
        if command == "/vin":
            if not account:
                return chat_id, "Please register before requesting a VIN check."
            parts = text.split()
            vin = normalize_vin(parts[1]) if len(parts) == 2 else None
            if not vin:
                return chat_id, _address(name, "Use /vin VIN with the 17-character VIN from the listing or seller. "
                                         "VINs cannot contain I, O or Q.")
            if not self.vin_checker:
                return chat_id, _address(name, "VIN history checks are not configured yet. Please contact /admin.")
            if not self.accounts.reserve_vin(user_id, request_id):
                message = "You have no VIN checks remaining."
                return chat_id, _address(name, message + "\n\n" + self._payment_options_message(user_id, channel))
            try:
                report = await self.vin_checker.check(vin, request_id=request_id)
            except VinCheckError as exc:
                self.accounts.finish_vin(request_id, delivered=False)
                return chat_id, _address(name, str(exc))
            except Exception as exc:
                self.accounts.finish_vin(request_id, delivered=False)
                log.error("VIN history request failed (%s)", type(exc).__name__)
                return chat_id, _address(name, "The VIN history service is temporarily unavailable. "
                                         "Please contact /admin before requesting the report again.")
            if not getattr(report, "has_report", True):
                self.accounts.finish_vin(request_id, delivered=False)
                return chat_id, _address(name, str(report))
            current_account = self.accounts.get(user_id)
            if self.accounts.is_blocked(user_id):
                self.accounts.finish_vin(request_id, delivered=False)
                return chat_id, "Your account is blocked. You can contact the administrator with /admin followed by your message."
            if not current_account:
                self.accounts.finish_vin(request_id, delivered=False)
                return chat_id, "Your account could not be found. Please contact /admin."
            return chat_id, Delivery(_address(name, report), vin_reservation_id=request_id)
        if command == "/editprofile" and account:
            self.accounts.edit_profile(user_id)
            skip = "keep your current name" if name else "leave it blank"
            return chat_id, _address(name, f"What is your full name? Send /skip to {skip}.")
        if command == "/profile" and account:
            remaining = (f"Search results remaining today: {max(account.plan.daily_results - self.accounts.used_today(user_id), 0)}"
                         if account.plan.daily_results is not None else "Search results: Unlimited")
            allowance = account.plan.vin_checks_per_payment
            vin_used, vin_period_end = self.accounts.vin_allowance_status(user_id) if allowance else (0, None)
            credits = self.accounts.vin_credits(user_id)
            vin_remaining = f"VIN checks remaining: {max(allowance - vin_used, 0) + credits}"
            final_expiry = account.plan_expires_at
            if final_expiry and final_expiry.tzinfo is None:
                final_expiry = final_expiry.replace(tzinfo=timezone.utc)
            if vin_period_end and final_expiry and vin_period_end < final_expiry:
                vin_remaining += f"\nVIN allowance renews: {_format_expiry(vin_period_end, self.accounts.timezone)}"
            expiry = (f"\nExpires: {_format_expiry(account.plan_expires_at, self.accounts.timezone)}"
                      if account.plan.code != "free" and account.plan_expires_at else "")
            upcoming = self.accounts.upcoming_periods(user_id)
            future = (f"\nNext paid period: {PLANS[upcoming[0]['plan_code']].name}, "
                      f"{_format_expiry(upcoming[0]['starts_at'], self.accounts.timezone)} to "
                      f"{_format_expiry(upcoming[0]['ends_at'], self.accounts.timezone)}"
                      + (f" ({len(upcoming)} prepaid periods remaining)" if len(upcoming) > 1 else "")) if upcoming else ""
            return chat_id, _address(name, f"Plan: {account.plan.name}{expiry}\n{remaining}\n{vin_remaining}\n"
                                     f"Email: {account.email or 'Not provided'}{future}\n"
                                     f"{'Telegram ID' if channel == 'telegram' else 'Account ID'}: {user_id}")
        if command == "/schedule" and account:
            if not account.plan.scheduled_searches:
                if self.schedules and text.partition(" ")[2].strip():
                    self.schedules.save_upgrade_request(user_id, request_id, text)
                return chat_id, _address(name, self._schedule_upgrade_message(user_id, channel))
            if not self.schedules:
                return chat_id, _address(name, "Scheduled searches are not configured yet.")
            body = text.partition(" ")[2].strip()
            local_time, separator, criteria = body.partition("|")
            if not separator or not criteria.strip():
                return chat_id, _address(name, "Use /schedule HH:MM | your car search. "
                                          f"Times are in {self.schedules.timezone_name}. "
                                          "Example: /schedule 07:00 | Find a GLE 450 in Lagos under ₦90m")
            if not may_be_car_related(criteria):
                return chat_id, _address(name, OUT_OF_SCOPE)
            if not is_car_related(criteria):
                # An unknown model needs interpretation before creating a
                # recurring job; the cheap filter cannot establish its scope.
                if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", local_time.strip()):
                    return chat_id, _address(name, "Use a 24-hour time such as 07:30")
                if len(criteria.strip()) > 3000:
                    return chat_id, _address(name, "Provide a search description of at most 3,000 characters")
                hour, minute = (int(part) for part in local_time.strip().split(":"))
                time_for_model = f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"
                request = (f"Schedule a daily search at {time_for_model} in {self.schedules.timezone_name}. "
                           f"Search criteria: {criteria.strip()}")
                return chat_id, await self._schedule_from_chat(account, chat_id, request,
                    request_id, direct_schedule=(local_time.strip(), criteria.strip()), channel=channel)
            try:
                schedule_id = self.schedules.add(user_id, chat_id, local_time.strip(), criteria.strip(),
                                                 request_id=request_id)
            except ValueError as exc:
                return chat_id, _address(name, str(exc))
            self.schedules.clear_draft(user_id)
            if self.analytics:
                self.analytics.tracking.clear_active(user_id, "schedule_setup", schedule_id=schedule_id)
            return chat_id, _address(name, f"Daily search scheduled for {local_time.strip()} {self.schedules.timezone_name}. "
                                      f"ID: {schedule_id}. Use /schedules to manage it.")
        if command == "/schedules" and account and self.schedules:
            rows = self.schedules.list_for_user(user_id)
            if not rows:
                return chat_id, _address(name, "You have no scheduled searches.")
            lines = ["Your daily searches:"]
            lines.extend(f"{row['schedule_id']} — {row['local_time']} {row['timezone_name']}: {row['criteria']}" for row in rows)
            lines.append("Remove one with /unschedule ID.")
            return chat_id, _address(name, "\n".join(lines))
        if command == "/resume_schedule" and account and self.schedules:
            if not account.plan.scheduled_searches:
                return chat_id, _address(name, self._schedule_upgrade_message(user_id, channel))
            pending = self.schedules.upgrade_request(user_id)
            if not pending:
                return chat_id, _address(name, "There is no saved schedule request. Send /schedule to start one.")
            replay = {"update_id": "resume:" + pending["request_id"],
                      "message": {"chat": {"id": chat_id, "type": "private"},
                                  "from": {"id": user_id}, "text": pending["request_text"]}}
            if channel == "website":
                replay["_channel"] = "website"
            result = await self.respond(replay)
            if result and not str(result[1]).endswith((SCHEDULE_FAILURE, SEARCH_UNAVAILABLE, FAILURE)):
                self.schedules.clear_upgrade_request(pending["user_id"], pending["request_id"])
            return result
        if command == "/unschedule" and account and self.schedules:
            schedule_id = text.partition(" ")[2].strip()
            if not schedule_id:
                return chat_id, _address(name, "Use /unschedule ID. Find the ID with /schedules.")
            removed = self.schedules.remove(user_id, schedule_id)
            return chat_id, _address(name, "Scheduled search removed." if removed else "No matching scheduled search found.")
        if command == "/cancel" and account and self.schedules and self.schedules.has_draft(user_id):
            self.schedules.clear_draft(user_id)
            pending = self.schedules.upgrade_request(user_id)
            if pending:
                self.schedules.clear_upgrade_request(pending["user_id"], pending["request_id"])
            if self.analytics:
                self.analytics.tracking.clear_active(user_id, "schedule_setup")
            return chat_id, _address(name, "I cancelled the schedule setup. No new search was scheduled.")
        if command == "/cancel" and account and self.schedules:
            pending = self.schedules.upgrade_request(user_id)
            if pending:
                self.schedules.clear_upgrade_request(pending["user_id"], pending["request_id"])
                return chat_id, _address(name, "I cancelled the saved schedule request. No search was scheduled.")
        if command in {"/new", "/clear"}:
            await self.agent.reset(chat_id, user_id)
            if account:
                if self.analytics:
                    self.analytics.tracking.clear_active(user_id, "manual")
                    self.analytics.tracking.clear_active(user_id, "schedule_setup")
                self.accounts.set_context(user_id, has_car_context=False, awaiting_clarification=False)
                if self.schedules:
                    self.schedules.clear_draft(user_id)
                    pending = self.schedules.upgrade_request(user_id)
                    if pending:
                        self.schedules.clear_upgrade_request(pending["user_id"], pending["request_id"])
            return chat_id, _address(name, "Your previous search has been cleared. What car are you looking for?")
        if command.startswith("/"):
            return chat_id, _address(name, "I don't recognise that command. Use /help to see what I can do.")
        if account:
            scheduled = update.get("_scheduled") if isinstance(update.get("_scheduled"), dict) else None
            if scheduled and not account.plan.scheduled_searches:
                return None
            # A retry may be a bare follow-up such as '7am'. Once the schedule
            # exists its draft is gone, so check the request before routing text.
            if not scheduled and self.schedules:
                existing = self.schedules.for_request(user_id, request_id)
                if existing:
                    self.schedules.clear_draft(user_id)
                    if self.analytics:
                        self.analytics.tracking.clear_active(user_id, "schedule_setup", schedule_id=existing["schedule_id"])
                    return chat_id, self._schedule_confirmation(name, existing)
            pending_schedule = bool(self.schedules and self.schedules.has_draft(user_id))
            if not scheduled and pending_schedule and text.casefold().rstrip(".! ") in {
                "cancel", "never mind", "nevermind", "forget it", "don't schedule it", "do not schedule it", "/cancel",
            }:
                self.schedules.clear_draft(user_id)
                pending = self.schedules.upgrade_request(user_id)
                if pending:
                    self.schedules.clear_upgrade_request(pending["user_id"], pending["request_id"])
                if self.analytics:
                    self.analytics.tracking.clear_active(user_id, "schedule_setup")
                return chat_id, _address(name, "I cancelled the schedule setup. No new search was scheduled.")
            natural_schedule = not scheduled and is_schedule_request(text, has_car_context=account.has_car_context)
            if natural_schedule or (not scheduled and pending_schedule and
                                    is_schedule_followup(text, has_car_context=account.has_car_context)):
                if not account.plan.scheduled_searches:
                    if self.schedules:
                        self.schedules.save_upgrade_request(user_id, request_id, text)
                    return chat_id, _address(name, self._schedule_upgrade_message(user_id, channel))
                if not pending_schedule and re.match(
                    r"^(?:please\s+)?(?:cancel|remove|delete|stop|pause|turn off)\b", text, re.IGNORECASE,
                ):
                    return chat_id, _address(name, "Use /schedules to find the ID, then /unschedule ID to remove it.")
                if unsupported_schedule(text):
                    return chat_id, _address(name, "I can currently schedule one search every day at a chosen time. "
                                              "Weekly, weekday-only and delayed-start schedules aren't supported yet.")
                return chat_id, await self._schedule_from_chat(account, chat_id, text, request_id, channel=channel)
            if not may_be_car_related(text, has_car_context=account.has_car_context,
                                      awaiting_clarification=account.awaiting_clarification):
                log.debug("Request rejected by car topic check")
                return chat_id, _address(name, OUT_OF_SCOPE)
            if not self.accounts.reserve_result(user_id, request_id):
                log.info("Search allowance unavailable", extra={"details": {"user_id": user_id}})
                current = self.accounts.get(user_id)
                limit = current.plan.daily_results if current else account.plan.daily_results
                if limit is None:
                    return chat_id, _address(name, "Your plan changed. Please retry your search.")
                message = (f"You've reached your daily limit of {limit} search result{'s' if limit != 1 else ''}. "
                           f"Your allowance resets at midnight {self.accounts.timezone.key} time.")
                return chat_id, _address(name, message + "\n\n" + self._payment_options_message(user_id, channel))
            usage_search_id = None
            log.debug("Search allowance reserved", extra={"details": {"scheduled": bool(scheduled),
                "plan": account.plan.code}})
            try:
                if self.analytics:
                    usage_search_id = (self.analytics.tracking.scheduled_run(
                        user_id, scheduled["schedule_id"], scheduled["local_day"], text,
                    ) if scheduled else self.analytics.tracking.active(user_id, "manual", text))
                options = {}
                warn = False

                def before_search():
                    nonlocal warn
                    until, warn = self.accounts.check_fair_use(user_id, request_id)
                    if until:
                        return (f"Manual searches are paused until {_format_expiry(until, self.accounts.timezone)} "
                                "because of repeated rapid searches. VIN checks and support are still available.")
                    return None

                if scheduled:
                    options["session_key"] = scheduled["schedule_id"]
                elif account.plan.code == "tier3_monthly":
                    options["before_search"] = before_search
                result = await self.agent.run(chat_id, user_id, text, **options)
            except Exception as exc:
                self.accounts.finish_result(request_id, delivered=False)
                if self.analytics:
                    usage = exc.usage if isinstance(exc, AgentExecutionError) else RunUsage()
                    self.analytics.record(user_id, request_id, self.agent.model, "error", usage, search_id=usage_search_id)
                if not isinstance(exc, AgentExecutionError):
                    log.error("Agent request failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
                return chat_id, _address(name, SEARCH_UNAVAILABLE if isinstance(exc, AgentAuthenticationError) else FAILURE)
            if result.outcome == "results" and not 1 <= result.result_count <= account.plan.listings_per_result:
                log.error("Search returned an invalid result set (%s listings)", result.result_count)
                result = AgentReply(incomplete_search_message(result.result_count), "no_results", 0, result.usage)
            if self.analytics:
                self.analytics.record(user_id, request_id, self.agent.model, result.outcome, result.usage,
                                      search_id=usage_search_id)
            log.info("Customer search completed", extra={"details": {"outcome": result.outcome,
                "listing_count": result.result_count,
                "usage": {"input_tokens": result.usage.input_tokens, "output_tokens": result.usage.output_tokens,
                          "web_search_calls": result.usage.web_search_calls,
                          "estimated_usd": result.usage.estimated_usd}}})
            if self.accounts.is_blocked(user_id):
                self.accounts.finish_result(request_id, delivered=False)
                return None if scheduled else (chat_id, "Your account is blocked. Contact the administrator with /admin.")
            if not scheduled and result.text.strip() != OUT_OF_SCOPE:
                self.accounts.set_context(user_id, has_car_context=True,
                                          awaiting_clarification=result.outcome == "clarification")
            if result.result_count == 0:
                self.accounts.finish_result(request_id, delivered=False)
            if warn:
                result = replace(result, text="Please slow down. More than 10 rapid searches in five minutes "
                                 "can temporarily pause manual searches.\n\n" + result.text)
            return chat_id, Delivery(
                _address(name, ("Scheduled search:\n" if scheduled else "") + result.text),
                reservation_id=request_id if result.result_count else None,
                listings=result.listings, scheduled=bool(scheduled),
            )
        return chat_id, await self.agent.reply(chat_id, user_id, text)

    def finish_delivery(self, delivery: Delivery, *, delivered: bool) -> None:
        if self.accounts and delivery.reservation_id:
            self.accounts.finish_result(delivery.reservation_id, delivered=delivered)
        if self.accounts and delivery.vin_reservation_id:
            self.accounts.finish_vin(delivery.vin_reservation_id, delivered=delivered)


async def _typing(bot: TelegramClient, chat_id: int) -> None:
    while True:
        try:
            await bot.typing(chat_id)
        except TelegramError:
            pass
        await asyncio.sleep(4)


async def worker(inbox: Inbox, service: ConversationService, bot: TelegramClient, website_store=None) -> None:
    while True:
        work = inbox.claim()
        if work is None:
            await asyncio.sleep(0.25)
            continue
        phase_started = time.monotonic()
        delivery = None
        context_token = None
        try:
            details = message_details(work.payload or {})
            if details is None:
                log.debug("Ignoring inbox item without a customer message", extra={"details": {"update_id": work.update_id}})
                inbox.finish(work.update_id)
                continue
            chat_id = details[0]
            website = (work.payload or {}).get("_channel") == "website"
            channel = "website" if website else "telegram"
            context_token = set_log_context(request_id=f"{channel}:{work.update_id}", user_id=details[1])
            log.info("Inbox item claimed", extra={"details": {"channel": channel,
                "phase": "prepare" if work.answer is None else "deliver", "next_part": work.next_part,
                "time_since_enqueue_ms": elapsed_since_enqueue_ms(work.payload or {})}})
            if work.answer is None:
                typing_task = None if website else asyncio.create_task(_typing(bot, chat_id))
                try:
                    response = await service.respond(work.payload or {})
                except Exception as exc:
                    # Do not log messages, credentials, provider payloads or exception URLs.
                    log.error("Agent request failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
                    response = (chat_id, FAILURE)
                finally:
                    if typing_task:
                        typing_task.cancel()
                        await asyncio.gather(typing_task, return_exceptions=True)
                if response is None:
                    inbox.finish(work.update_id)
                    log.debug("Inbox item completed without a reply")
                else:
                    payload = response[1].serialize() if isinstance(response[1], Delivery) else response[1]
                    inbox.prepare(work.update_id, payload)
                    log.info("Reply prepared for delivery", extra={"details": {
                        "channel": channel, "processing_ms": round((time.monotonic() - phase_started) * 1000)}})
                continue

            delivery = Delivery.deserialize(
                work.answer, retired_reply=lambda: service._payment_options_message(details[1], channel))
            async with service.delivery_lock(details[1]):
                if (work.payload or {}).get("_scheduled") and not delivery.scheduled:
                    delivery = replace(delivery, scheduled=True)
                if work.next_part == 0:
                    checked = service.check_blacklisted_delivery(details[1], delivery)
                    if checked != delivery:
                        delivery = checked
                        inbox.replace_answer(work.update_id, delivery.serialize())
                if delivery.listings and work.next_part == 0:
                    checked = service.check_listing_delivery(details[1], delivery)
                    if checked != delivery:
                        delivery = checked
                        inbox.replace_answer(work.update_id, delivery.serialize())
                if website:
                    if website_store is None:
                        raise RuntimeError("Website delivery is not configured")
                    website_store.deliver(details[1], work.update_id, delivery)
                    log.info("Reply delivered", extra={"details": {"channel": "website",
                        "delivery_ms": round((time.monotonic() - phase_started) * 1000),
                        "time_since_enqueue_ms": elapsed_since_enqueue_ms(work.payload or {})}})
                    continue
                text_parts = split_message(delivery.text)
                if delivery.vin_reservation_id:
                    text_parts = [rewrite_report_links(part, service.website_public_url) for part in text_parts]
                actions = [("text", part) for part in text_parts]
                # Older queued replies may have sent some text or photos already.
                # Advance their former photo slots without sending any images.
                actions.extend(("retired_photo", None) for _ in range(delivery.legacy_photo_count))
                for index in range(work.next_part, len(actions)):
                    kind, content = actions[index]
                    log.log(TRACE, "Sending reply part", extra={"details": {"part": index + 1,
                        "parts": len(actions), "kind": kind}})
                    if kind == "retired_photo":
                        pass
                    else:
                        formatted, entities, keyboard = listing_message(content, delivery.listings)
                        if entities:
                            await bot.send_message(chat_id, formatted, entities=entities, reply_markup=keyboard)
                        else:
                            await bot.send_message(chat_id, formatted)
                        if service.listing_history and delivery.listings:
                            sent = (delivery.listings if index == len(text_parts) - 1 else
                                    [item for item in delivery.listings if item.get("url", "") in content])
                            service.listing_history.record(details[1], sent, scheduled=delivery.scheduled)
                            if sent and delivery.reservation_id and service.accounts:
                                service.accounts.marketing.delivered_now(details[1], delivery.reservation_id, "telegram")
                    inbox.part_sent(work.update_id, index + 1)
                service.finish_delivery(delivery, delivered=True)
                inbox.finish(work.update_id)
                log.info("Reply delivered", extra={"details": {"channel": "telegram", "parts": len(actions),
                    "delivery_ms": round((time.monotonic() - phase_started) * 1000),
                    "time_since_enqueue_ms": elapsed_since_enqueue_ms(work.payload or {})}})
        except TelegramError as exc:
            if exc.code in {400, 403, 404}:
                # A blocked bot or invalid chat cannot be fixed by repeating the same send.
                if delivery:
                    service.finish_delivery(delivery, delivered=False)
                inbox.finish(work.update_id)
                log.warning("Telegram rejected a reply (%s)", exc.code)
            else:
                inbox.retry(work.update_id)
                log.warning("Telegram delivery failed (%s); retrying", exc.code or "network")
                await asyncio.sleep(min(max(exc.retry_after or 2, 1), 60))
        except Exception as exc:
            inbox.retry(work.update_id)
            log.error("Could not process an update (%s)", type(exc).__name__, extra={"details": error_details(exc)})
            await asyncio.sleep(2)
        finally:
            if context_token is not None:
                reset_log_context(context_token)


async def poll(inbox: Inbox, bot: TelegramClient, service: ConversationService) -> None:
    delay = 1
    while True:
        try:
            updates = await bot.get_updates(inbox.offset())
            inbox.ingest(updates)
            if updates:
                log.debug("Telegram updates queued", extra={"details": {"count": len(updates)}})
            delay = 1
        except TelegramError as exc:
            if exc.code in {401, 403, 404, 409}:
                raise
            log.warning("Telegram polling failed (%s); retrying", exc.code or "network")
            await asyncio.sleep(min(exc.retry_after or delay, 60))
            delay = min(delay * 2, 30)


async def scheduler(schedules: Schedules) -> None:
    while True:
        try:
            count = schedules.enqueue_due()
            if count:
                log.info("Scheduled searches queued", extra={"details": {"count": count}})
        except Exception as exc:
            log.error("Could not queue scheduled searches (%s)", type(exc).__name__)
        await asyncio.sleep(30)


async def run_bot(inbox: Inbox, service: ConversationService, bot: TelegramClient, workers: int,
                  schedules: Schedules | None = None, website_store=None, *, poll_telegram: bool = True) -> None:
    tasks = []
    if poll_telegram:
        tasks.append(asyncio.create_task(poll(inbox, bot, service)))
    tasks.extend(asyncio.create_task(worker(inbox, service, bot, website_store)) for _ in range(workers))
    if schedules:
        tasks.append(asyncio.create_task(scheduler(schedules)))
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

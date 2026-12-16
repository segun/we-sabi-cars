"""Subscription entitlements and published prices."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import calendar

VIN_PRICE_USD = Decimal("1.50")
LISTINGS_PER_RESULT = 5


@dataclass(frozen=True)
class Plan:
    code: str
    name: str
    price_usd: Decimal
    duration_days: int | None
    daily_results: int | None
    vin_checks_per_payment: int = 0
    listings_per_result: int = LISTINGS_PER_RESULT
    scheduled_searches: bool = False


PLANS = {
    "free": Plan("free", "Free", Decimal("0.00"), None, 1),
    "tier1_weekly": Plan("tier1_weekly", "Tier 1 weekly", Decimal("5.00"), 7, 5),
    "tier1_monthly": Plan("tier1_monthly", "Tier 1 monthly", Decimal("15.00"), 30, 5),
    "tier2_monthly": Plan("tier2_monthly", "Tier 2 monthly", Decimal("30.00"), 30, 10, scheduled_searches=True),
    "tier3_monthly": Plan("tier3_monthly", "Tier 3 monthly", Decimal("100.00"), 30, None, scheduled_searches=True),
}


def legacy_plan(code: str) -> Plan:
    """Keep finite prepaid balances from plans sold before separate VIN purchases."""
    limits = {"tier1_weekly": 7, "tier1_monthly": 30, "tier2_monthly": 150}
    return replace(PLANS[code], vin_checks_per_payment=limits.get(code, 0))


def segment_plan(segment) -> Plan:
    # Some historical periods used NULL for unlimited VINs. Only searches can be unlimited.
    return replace(PLANS[segment["plan_code"]], vin_checks_per_payment=segment["vin_limit"] or 0)


def active_plan(code: str | None, expires_at: datetime | None, now: datetime | None = None) -> Plan:
    if code not in PLANS or code == "free" or expires_at is None:
        return PLANS["free"]
    now = now or datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return PLANS[code] if expires_at > now else PLANS["free"]


def plan_expiry(plan: Plan, starts_at: datetime) -> datetime | None:
    if plan.code == "free":
        return None
    if plan.code.endswith("_monthly"):
        month = starts_at.month % 12 + 1
        year = starts_at.year + (starts_at.month == 12)
        day = min(starts_at.day, calendar.monthrange(year, month)[1])
        return starts_at.replace(year=year, month=month, day=day)
    return starts_at + timedelta(days=plan.duration_days or 0)

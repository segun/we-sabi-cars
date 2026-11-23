"""Subscription entitlements and published prices."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import calendar

NGN_PER_STAR = 25
NGN_PER_USD = 1250
LISTINGS_PER_RESULT = 5
PRICE_SCHEDULE_REVISION = "2026-11-five-listings"


@dataclass(frozen=True)
class Plan:
    code: str
    name: str
    price_ngn: int
    duration_days: int | None
    daily_results: int | None
    vin_checks_per_payment: int | None
    listings_per_result: int = LISTINGS_PER_RESULT
    scheduled_searches: bool = False
    listing_photos: bool = False

    @property
    def price_stars(self) -> int:
        return (self.price_ngn + NGN_PER_STAR - 1) // NGN_PER_STAR

    @property
    def price_usd(self) -> Decimal:
        return (Decimal(self.price_ngn) / NGN_PER_USD).quantize(Decimal("0.01"))


PLANS = {
    "free": Plan("free", "Free", 0, None, 1, 0),
    "tier1_weekly": Plan("tier1_weekly", "Tier 1 weekly", 25_000, 7, 5, 7),
    "tier1_monthly": Plan("tier1_monthly", "Tier 1 monthly", 75_000, 30, 5, 30),
    "tier2_monthly": Plan("tier2_monthly", "Tier 2 monthly", 250_000, 30, 10, 150, scheduled_searches=True),
    "tier3_monthly": Plan("tier3_monthly", "Tier 3 monthly", 750_000, 30, None, None,
                          scheduled_searches=True, listing_photos=True),
}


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

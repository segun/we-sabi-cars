"""Paid plan changes without discarding existing subscription periods."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import uuid

from car_finder.plans import PLANS, Plan, active_plan, legacy_plan, plan_expiry, segment_plan
from car_finder.account_links import linked_counterpart


def initialize_subscriptions(database) -> None:
    with database.transaction(write=True) as q:
        segment_index = ", INDEX subscription_segment_user (user_id, starts_at, ends_at)" if database.mysql else ""
        quote_index = ", INDEX subscription_quote_user (user_id)" if database.mysql else ""
        q.execute(f"""CREATE TABLE IF NOT EXISTS subscription_segments (
            segment_id VARCHAR(40) PRIMARY KEY, user_id BIGINT NOT NULL,
            plan_code VARCHAR(32) NOT NULL, starts_at VARCHAR(40) NOT NULL,
            ends_at VARCHAR(40) NOT NULL, vin_starts_at VARCHAR(40) NOT NULL,
            vin_limit INTEGER, rate_anchor VARCHAR(40) NOT NULL,
            created_at VARCHAR(40) NOT NULL, source VARCHAR(100) NOT NULL{segment_index}
        )""")
        q.execute(f"""CREATE TABLE IF NOT EXISTS subscription_purchase_quotes (
            quote_id VARCHAR(120) PRIMARY KEY, user_id BIGINT NOT NULL,
            kind VARCHAR(16) NOT NULL, from_plan VARCHAR(32), to_plan VARCHAR(32) NOT NULL,
            currency VARCHAR(8) NOT NULL, amount VARCHAR(32) NOT NULL,
            period_start VARCHAR(40), period_end VARCHAR(40), vin_starts_at VARCHAR(40),
            vin_limit INTEGER, rate_anchor VARCHAR(40), state_marker VARCHAR(200),
            quoted_at VARCHAR(40) NOT NULL{quote_index}
        )""")
        q.execute("""CREATE TABLE IF NOT EXISTS subscription_quote_periods (
            quote_id VARCHAR(120) NOT NULL, period_index INTEGER NOT NULL,
            from_plan VARCHAR(32) NOT NULL, starts_at VARCHAR(40) NOT NULL,
            ends_at VARCHAR(40) NOT NULL, vin_starts_at VARCHAR(40) NOT NULL,
            vin_limit INTEGER, rate_anchor VARCHAR(40) NOT NULL,
            state_marker VARCHAR(200) NOT NULL, amount VARCHAR(32) NOT NULL,
            PRIMARY KEY (quote_id, period_index)
        )""")
        q.execute("""CREATE TABLE IF NOT EXISTS subscription_quote_deadlines (
            quote_id VARCHAR(120) PRIMARY KEY, report_before VARCHAR(40) NOT NULL
        )""")
        q.execute("""CREATE TABLE IF NOT EXISTS subscription_segment_revocations (
            segment_id VARCHAR(40) PRIMARY KEY, revoked_at VARCHAR(40) NOT NULL,
            source VARCHAR(100) NOT NULL
        )""")
        q.execute("""CREATE TABLE IF NOT EXISTS subscription_period_replacements (
            replacement_segment_id VARCHAR(40) NOT NULL, source_marker VARCHAR(120) NOT NULL,
            PRIMARY KEY (replacement_segment_id, source_marker)
        )""")
        q.execute("""CREATE TABLE IF NOT EXISTS subscription_segment_vin_carries (
            segment_id VARCHAR(40) NOT NULL, starts_at VARCHAR(40) NOT NULL,
            ends_at VARCHAR(40) NOT NULL, PRIMARY KEY (segment_id, starts_at, ends_at)
        )""")
        if not database.mysql:
            q.execute("CREATE INDEX IF NOT EXISTS subscription_segment_user ON subscription_segments(user_id, starts_at, ends_at)")
            q.execute("CREATE INDEX IF NOT EXISTS subscription_quote_user ON subscription_purchase_quotes(user_id)")


def utc(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    result = datetime.fromisoformat(value) if isinstance(value, str) else value
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _seconds(delta) -> Decimal:
    return (Decimal(delta.days) * 86400 + Decimal(delta.seconds)
            + Decimal(delta.microseconds) / 1_000_000)


def _tier(code: str) -> int:
    return {"free": 0, "tier1_weekly": 1, "tier1_monthly": 1,
            "tier2_monthly": 2, "tier3_monthly": 3}.get(code, 0)


def replaced_markers(q, owner: int, as_of: datetime | None = None) -> set[str]:
    rows = q.execute("""SELECT r.source_marker, s.created_at FROM subscription_period_replacements r
        JOIN subscription_segments s ON s.segment_id=r.replacement_segment_id
        LEFT JOIN subscription_segment_revocations v ON v.segment_id=s.segment_id
        WHERE s.user_id=? AND v.segment_id IS NULL""", (owner,)).fetchall()
    return {row["source_marker"] for row in rows if as_of is None or utc(row["created_at"]) <= as_of}


def unrevoked_segments(q, owner: int, *, as_of: datetime | None = None, include_replaced: bool = False):
    rows = q.execute("""SELECT s.* FROM subscription_segments s
        LEFT JOIN subscription_segment_revocations r ON r.segment_id=s.segment_id
        WHERE s.user_id=? AND r.segment_id IS NULL""", (owner,)).fetchall()
    replaced = set() if include_replaced else replaced_markers(q, owner, as_of)
    return [row for row in rows if (as_of is None or utc(row["created_at"]) <= as_of)
            and "segment:" + row["segment_id"] not in replaced]


def active_segment(q, owner: int, now: datetime):
    rows = unrevoked_segments(q, owner, as_of=now)
    active = [row for row in rows if utc(row["starts_at"]) <= now < utc(row["ends_at"])]
    if not active:
        return None
    return max(active, key=lambda row: (utc(row["starts_at"]), utc(row["created_at"]), row["segment_id"]))


@dataclass(frozen=True)
class SubscriptionState:
    plan: Plan
    starts_at: datetime
    ends_at: datetime
    vin_starts_at: datetime
    rate_anchor: datetime
    marker: str


def current_state(q, accounts, owner: int, customer, now: datetime) -> SubscriptionState | None:
    segment = active_segment(q, owner, now)
    if segment:
        plan = segment_plan(segment)
        return SubscriptionState(plan, utc(segment["starts_at"]), utc(segment["ends_at"]),
                                 utc(segment["vin_starts_at"]), utc(segment["rate_anchor"]),
                                 "segment:" + segment["segment_id"])
    plan = active_plan(customer["plan_code"], utc(customer["plan_expires_at"]), now)
    if plan.code == "free":
        return None
    start, end = accounts._vin_allowance_period(q, owner, customer, now)
    if end > plan_expiry(plan, now):
        # Partial legacy histories can collapse several prepaid periods into
        # one. Reconstruct the current boundary from the final expiry.
        end = utc(customer["plan_expires_at"])
        previous = accounts._previous_period_start(plan.code, end)
        while previous > now:
            end, previous = previous, accounts._previous_period_start(plan.code, previous)
        start = previous
    marker = f"base:{plan.code}:{start.isoformat()}:{end.isoformat()}"
    return SubscriptionState(legacy_plan(plan.code), start, end, start, start, marker)


def future_states(q, accounts, owner: int, customer, current: SubscriptionState, now: datetime) -> list[SubscriptionState]:
    other = linked_counterpart(q, owner)
    periods = accounts._subscription_periods(q, owner, now, linked_website_id=other)
    expiry = utc(customer["plan_expires_at"])
    if (not periods or periods[-1][2] != expiry or periods[-1][0] != customer["plan_code"]
            or any(start < current.ends_at < end for _, start, end in periods)):
        # Older imported subscriptions may have only a final expiry. Rebuild
        # their future boundaries using the same inference as VIN allowances.
        periods = []
        code = customer["plan_code"]
        end = expiry
        while end and code in PLANS and code != "free" and end > current.ends_at:
            start = max(accounts._previous_period_start(code, end), current.ends_at)
            periods.append((code, start, end))
            end = start
        periods.reverse()
    replaced = replaced_markers(q, owner, now)
    future = {start: (code, start, end) for code, start, end in periods
              if start >= current.ends_at and f"base:{code}:{start.isoformat()}:{end.isoformat()}" not in replaced}
    segments = unrevoked_segments(q, owner, as_of=now)
    for segment in segments:
        start = utc(segment["starts_at"])
        if start >= current.ends_at:
            future.setdefault(start, None)
    result = []
    for start, base in sorted(future.items()):
        segment = active_segment(q, owner, start)
        if segment:
            plan = segment_plan(segment)
            result.append(SubscriptionState(plan, start, utc(segment["ends_at"]),
                                            utc(segment["vin_starts_at"]), utc(segment["rate_anchor"]),
                                            "segment:" + segment["segment_id"]))
        elif base:
            code, start, end = base
            result.append(SubscriptionState(legacy_plan(code), start, end, start, start,
                                            f"base:{code}:{start.isoformat()}:{end.isoformat()}"))
    return result


def _fingerprint(states: list[SubscriptionState]) -> str:
    data = [(s.marker, s.plan.code, s.starts_at.isoformat(), s.ends_at.isoformat(),
             s.vin_starts_at.isoformat(), s.plan.vin_checks_per_payment) for s in states]
    return sha256(repr(data).encode("utf-8")).hexdigest()


def quote_details(q, quote_id: str) -> dict | None:
    row = q.execute("SELECT * FROM subscription_purchase_quotes WHERE quote_id=?", (quote_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    result["report_before"] = upgrade_report_deadline(q, row).isoformat()
    result["periods"] = [dict(period) for period in q.execute(
        "SELECT * FROM subscription_quote_periods WHERE quote_id=? ORDER BY period_index", (quote_id,)).fetchall()]
    return result


def upgrade_report_deadline(q, quote) -> datetime:
    deadline = q.execute("SELECT report_before FROM subscription_quote_deadlines WHERE quote_id=?",
                         (quote["quote_id"],)).fetchone()
    period_end = utc(quote["period_end"])
    return min(period_end, utc(deadline["report_before"])) if deadline else period_end


def _term_seconds(plan: Plan, anchor: datetime) -> Decimal:
    return _seconds(plan_expiry(plan, anchor) - anchor)


def create_upgrade_quote(q, accounts, owner: int, customer, target_code: str,
                         currency: str, prices: dict[str, Decimal],
                         quote_id: str, now: datetime):
    state = current_state(q, accounts, owner, customer, now)
    if not state or _tier(target_code) <= _tier(state.plan.code):
        return None
    states = [state] + future_states(q, accounts, owner, customer, state, now)
    target = PLANS[target_code]
    periods = []
    price = Decimal(0)
    for index, period in enumerate(states):
        if _tier(period.plan.code) >= _tier(target_code):
            continue
        old_price = prices.get(period.plan.code)
        target_price = prices.get(target_code)
        if old_price is None or target_price is None:
            raise ValueError(f"Prices for all prepaid periods must be configured in {currency}. Please contact /paysupport.")
        remaining = _seconds(period.ends_at - (now if index == 0 else period.starts_at))
        old_term = _term_seconds(period.plan, period.rate_anchor)
        target_term = _term_seconds(target, period.rate_anchor)
        difference = remaining * (target_price / target_term - old_price / old_term)
        if difference <= 0:
            raise ValueError("This upgrade needs a manual price review. Please contact /paysupport.")
        price += difference
        # Search upgrades preserve previously paid VIN benefits and usage.
        periods.append((period, period.plan.vin_checks_per_payment, difference))
    price = price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if price <= 0:
        raise ValueError("This upgrade needs a manual price review. Please contact /paysupport.")
    cap = periods[0][1]
    q.execute("""INSERT INTO subscription_purchase_quotes
        (quote_id,user_id,kind,from_plan,to_plan,currency,amount,period_start,period_end,
         vin_starts_at,vin_limit,rate_anchor,state_marker,quoted_at)
        VALUES (?, ?, 'upgrade', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (quote_id, owner, state.plan.code, target_code, currency, str(price), state.starts_at.isoformat(),
         state.ends_at.isoformat(), state.vin_starts_at.isoformat(), cap, state.rate_anchor.isoformat(),
         _fingerprint(states), now.isoformat()))
    for index, (period, period_cap, difference) in enumerate(periods):
        q.execute("""INSERT INTO subscription_quote_periods
            (quote_id,period_index,from_plan,starts_at,ends_at,vin_starts_at,vin_limit,rate_anchor,state_marker,amount)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (quote_id, index, period.plan.code, period.starts_at.isoformat(), period.ends_at.isoformat(),
             period.vin_starts_at.isoformat(), period_cap, period.rate_anchor.isoformat(), period.marker,
             str(difference.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))))
    return quote_details(q, quote_id)


def valid_upgrade(q, accounts, owner: int, customer, quote, now: datetime) -> bool:
    if not quote or quote["user_id"] != owner or utc(quote["period_end"]) <= now:
        return False
    state = current_state(q, accounts, owner, customer, now)
    if not state or state.plan.code != quote["from_plan"] or state.ends_at != utc(quote["period_end"]):
        return False
    return _fingerprint([state] + future_states(q, accounts, owner, customer, state, now)) == quote["state_marker"]


def _subscription_changed_after(q, owner: int, quoted_at: datetime) -> bool:
    other = linked_counterpart(q, owner)
    other = owner if other is None else other
    changes = q.execute("SELECT recorded_at FROM subscription_changes WHERE user_id IN (?, ?)", (owner, other)).fetchall()
    if any(utc(change["recorded_at"]) > quoted_at for change in changes):
        return True
    segments = q.execute("SELECT segment_id, created_at FROM subscription_segments WHERE user_id IN (?, ?)",
                         (owner, other)).fetchall()
    if any(utc(segment["created_at"]) > quoted_at for segment in segments):
        return True
    revocations = q.execute("""SELECT r.revoked_at FROM subscription_segment_revocations r
        JOIN subscription_segments s ON s.segment_id=r.segment_id WHERE s.user_id IN (?, ?)""", (owner, other)).fetchall()
    return any(utc(revocation["revoked_at"]) > quoted_at for revocation in revocations)


class UpgradeConflict(ValueError):
    """The paid quote can no longer be applied to this account."""


def activate_upgrade(q, accounts, owner: int, customer, quote, now: datetime, source: str,
                     *, preserve_quoted_time: bool = False, reported_at: datetime | None = None) -> dict:
    quoted_at = utc(quote["quoted_at"])
    checked_at = quoted_at if preserve_quoted_time else now
    if (preserve_quoted_time and (not reported_at or not quoted_at <= reported_at < upgrade_report_deadline(q, quote)
                                 or now < reported_at or _subscription_changed_after(q, owner, quoted_at))):
        raise UpgradeConflict("The upgrade period or plan changed.")
    if not valid_upgrade(q, accounts, owner, customer, quote, checked_at):
        raise UpgradeConflict("The upgrade period or plan changed.")
    periods = q.execute("SELECT * FROM subscription_quote_periods WHERE quote_id=? ORDER BY period_index",
                        (quote["quote_id"],)).fetchall()
    if not periods:
        raise UpgradeConflict("The upgrade quote is incomplete.")
    if preserve_quoted_time:
        current = current_state(q, accounts, owner, customer, quoted_at)
        states = [current] + future_states(q, accounts, owner, customer, current, quoted_at)
        upgraded = {period["state_marker"]: period for period in periods}
        state_markers = {state.marker for state in states}
        if (any(period["state_marker"] not in state_markers for period in periods)
                or any(_tier(state.plan.code) < _tier(quote["to_plan"]) and state.marker not in upgraded
                       for state in states)):
            raise UpgradeConflict("The upgrade quote is incomplete.")
        other = linked_counterpart(q, owner)
        base_periods = accounts._subscription_periods(q, owner, quoted_at, linked_website_id=other)
        delay = now - quoted_at
        first_end = final_end = None
        for index, state in enumerate(states):
            period = upgraded.get(state.marker)
            start = now if index == 0 else state.starts_at + delay
            end = state.ends_at + delay
            plan_code = quote["to_plan"] if period else state.plan.code
            vin_limit = (period["vin_limit"] or 0) if period else state.plan.vin_checks_per_payment
            segment_id = str(uuid.uuid4())
            q.execute("""INSERT INTO subscription_segments
                (segment_id,user_id,plan_code,starts_at,ends_at,vin_starts_at,vin_limit,rate_anchor,created_at,source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (segment_id, owner, plan_code, start.isoformat(), end.isoformat(), start.isoformat(), vin_limit,
                 state.rate_anchor.isoformat(), now.isoformat(), source if index == 0 else source + ":future"))
            markers = {state.marker}
            for code, base_start, base_end in base_periods:
                if base_start == state.starts_at and base_end == state.ends_at:
                    markers.add(f"base:{code}:{base_start.isoformat()}:{base_end.isoformat()}")
            for marker in markers:
                q.execute("INSERT INTO subscription_period_replacements(replacement_segment_id,source_marker) VALUES (?, ?)",
                          (segment_id, marker))
            carries = set()
            if state.marker.startswith("segment:"):
                old_segment = state.marker.removeprefix("segment:")
                for carry in q.execute("SELECT starts_at,ends_at FROM subscription_segment_vin_carries WHERE segment_id=?",
                                       (old_segment,)).fetchall():
                    carries.add((carry["starts_at"], carry["ends_at"]))
            carry_end = min(state.ends_at, now)
            if state.vin_starts_at < carry_end:
                carries.add((state.vin_starts_at.isoformat(), carry_end.isoformat()))
            for carry_start, carry_end_value in carries:
                q.execute("INSERT INTO subscription_segment_vin_carries(segment_id,starts_at,ends_at) VALUES (?, ?, ?)",
                          (segment_id, carry_start, carry_end_value))
            if first_end is None:
                first_end = end
            final_end = end
        return {"starts_at": now.isoformat(), "expires_at": first_end.isoformat(),
                "final_expires_at": final_end.isoformat(), "kind": "upgrade"}
    for index, period in enumerate(periods):
        q.execute("""INSERT INTO subscription_segments
            (segment_id,user_id,plan_code,starts_at,ends_at,vin_starts_at,vin_limit,rate_anchor,created_at,source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(uuid.uuid4()), owner, quote["to_plan"], now.isoformat() if index == 0 else period["starts_at"],
             period["ends_at"], period["vin_starts_at"], period["vin_limit"] or 0, period["rate_anchor"], now.isoformat(),
             source if index == 0 else source + ":future"))
    return {"starts_at": now.isoformat(), "expires_at": quote["period_end"], "kind": "upgrade"}


def last_paid_end(q, owner: int, customer, now: datetime) -> datetime:
    ends = [now]
    if customer["plan_expires_at"]:
        ends.append(utc(customer["plan_expires_at"]))
    for row in unrevoked_segments(q, owner):
        ends.append(utc(row["ends_at"]))
    return max(ends)


def queue_plan(q, owner: int, customer, code: str, now: datetime, source: str, *, duration=None) -> dict:
    start = last_paid_end(q, owner, customer, now)
    end = start + duration if duration is not None else plan_expiry(PLANS[code], start)
    q.execute("""INSERT INTO subscription_segments
        (segment_id,user_id,plan_code,starts_at,ends_at,vin_starts_at,vin_limit,rate_anchor,created_at,source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (str(uuid.uuid4()), owner, code, start.isoformat(), end.isoformat(), start.isoformat(),
         PLANS[code].vin_checks_per_payment, start.isoformat(), now.isoformat(), source))
    return {"starts_at": start.isoformat(), "expires_at": end.isoformat(), "kind": "queued" if start > now else "grant"}

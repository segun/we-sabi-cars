"""Record per-run usage and conservative estimates for pricing decisions."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid

from car_finder.database import Database
from car_finder.account_links import initialize_links
from car_finder.plans import PLANS, active_plan
from car_finder.subscription_upgrades import active_segment, initialize_subscriptions
from car_finder.usage_tracking import UsageTracking


@dataclass(frozen=True)
class RunUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    web_search_calls: int = 0
    estimated_usd: Decimal | None = None
    components: tuple["AgentUsage", ...] = ()


@dataclass(frozen=True)
class AgentUsage:
    agent: str
    model: str
    calls: int
    usage: RunUsage


# Standard API rates per million tokens, checked 23 November 2026. Cache
# writes assume 30-minute retention. The app does not request Fast or Batch.
MODEL_RATES = {
    "gpt-6.2-astra": ("8", "0.4", "10", "40"),
    "gpt-6.2-sol": ("2", "0.1", "2.5", "10"),
    "gpt-6.1-terra": ("1", "0.05", "1.25", "5"),
    "gpt-6-luna": ("0.1", "0.01", "0.125", "0.5"),
}


def usage_for_responses(model: str, responses: list[object]) -> RunUsage:
    """Estimate standard-rate charges; raw counts remain available for reconciliation."""
    total_in = total_cached = total_write = total_out = searches = 0
    estimate = Decimal(0)
    rates = MODEL_RATES.get(model)
    priced = rates is not None
    for response in responses:
        usage = getattr(response, "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        details = getattr(usage, "input_tokens_details", None)
        cached = int(getattr(details, "cached_tokens", 0) or 0)
        cache_write = int(getattr(details, "cache_write_tokens", 0) or 0)
        cached = max(0, min(cached, input_tokens))
        cache_write = max(0, min(cache_write, input_tokens - cached))
        total_in += input_tokens
        total_cached += cached
        total_write += cache_write
        total_out += output_tokens
        for item in getattr(response, "output", []) or []:
            if getattr(item, "type", None) == "web_search_call":
                action = getattr(item, "action", None)
                action_type = getattr(action, "type", None)
                if action_type == "search":
                    searches += 1
                elif action_type not in {"open_page", "find_in_page"}:
                    priced = False
                if getattr(item, "status", "completed") != "completed":
                    priced = False
        if usage is None or input_tokens + output_tokens == 0:
            priced = False
        if priced and rates:
            long_context = input_tokens > 272_000
            input_rate, cached_rate, write_rate, output_rate = map(Decimal, rates)
            if long_context:
                input_rate *= 2
                cached_rate *= 2
                write_rate *= 2
                output_rate *= Decimal("1.5")
            estimate += (
                Decimal(input_tokens - cached - cache_write) * input_rate
                + Decimal(cached) * cached_rate + Decimal(cache_write) * write_rate
                + Decimal(output_tokens) * output_rate
            ) / Decimal(1_000_000)
    if priced:
        estimate += Decimal(searches) * Decimal("0.01")
    # A missing provider usage payload is not a zero-cost call.
    if not responses or total_in + total_out == 0:
        priced = False
    return RunUsage(total_in, total_cached, total_write, total_out, searches, estimate if priced else None)


def combine_agent_usage(components: tuple[AgentUsage, ...]) -> RunUsage:
    """Keep a request's totals while pricing each agent at its own rate."""
    estimates = [item.usage.estimated_usd for item in components]
    return RunUsage(
        sum(item.usage.input_tokens for item in components),
        sum(item.usage.cached_input_tokens for item in components),
        sum(item.usage.cache_write_tokens for item in components),
        sum(item.usage.output_tokens for item in components),
        sum(item.usage.web_search_calls for item in components),
        sum(estimates, Decimal(0)) if estimates and all(value is not None for value in estimates) else None,
        components,
    )


class Analytics:
    def __init__(self, database: Database):
        self.db = database
        initialize_links(database)
        initialize_subscriptions(database)
        with database.transaction(write=True) as q:
            index = ", INDEX usage_occurred_at (occurred_at)" if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS usage_events (
                event_id VARCHAR(36) PRIMARY KEY, user_id BIGINT NOT NULL,
                request_id VARCHAR(100) NOT NULL, occurred_at VARCHAR(40) NOT NULL,
                model VARCHAR(100) NOT NULL, outcome VARCHAR(32) NOT NULL,
                input_tokens BIGINT NOT NULL, cached_input_tokens BIGINT NOT NULL,
                cache_write_tokens BIGINT NOT NULL, output_tokens BIGINT NOT NULL,
                web_search_calls INT NOT NULL, estimated_usd VARCHAR(40){index}
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS usage_agent_components (
                event_id VARCHAR(36) NOT NULL, agent VARCHAR(100) NOT NULL,
                model VARCHAR(100) NOT NULL, calls INT NOT NULL,
                input_tokens BIGINT NOT NULL, cached_input_tokens BIGINT NOT NULL,
                cache_write_tokens BIGINT NOT NULL, output_tokens BIGINT NOT NULL,
                web_search_calls INT NOT NULL, estimated_usd VARCHAR(40),
                PRIMARY KEY (event_id, agent, model)
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS usage_occurred_at ON usage_events(occurred_at)")
        self.tracking = UsageTracking(database)

    def record(self, user_id: int, request_id: str, model: str, outcome: str, usage: RunUsage,
               *, search_id: str | None = None) -> None:
        event_id = str(uuid.uuid4())
        with self.db.transaction(write=True) as q:
            if search_id and not q.execute("SELECT search_id FROM usage_searches WHERE search_id=? AND user_id=?",
                                           (search_id, user_id)).fetchone():
                raise ValueError("Usage search does not belong to this account")
            models = {item.model for item in usage.components}
            event_model = next(iter(models)) if len(models) == 1 else "mixed" if models else model
            q.execute("""INSERT INTO usage_events
                (event_id, user_id, request_id, occurred_at, model, outcome, input_tokens,
                 cached_input_tokens, cache_write_tokens, output_tokens, web_search_calls, estimated_usd)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                event_id, user_id, request_id, datetime.now(timezone.utc).isoformat(),
                event_model, outcome, usage.input_tokens, usage.cached_input_tokens,
                usage.cache_write_tokens, usage.output_tokens, usage.web_search_calls,
                str(usage.estimated_usd) if usage.estimated_usd is not None and outcome != "error" else None,
            ))
            if search_id:
                q.execute("INSERT INTO usage_attributions(event_id, search_id) VALUES (?, ?)", (event_id, search_id))
            for item in usage.components:
                part = item.usage
                q.execute("""INSERT INTO usage_agent_components
                    (event_id, agent, model, calls, input_tokens, cached_input_tokens,
                     cache_write_tokens, output_tokens, web_search_calls, estimated_usd)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (
                    event_id, item.agent, item.model, item.calls, part.input_tokens,
                    part.cached_input_tokens, part.cache_write_tokens, part.output_tokens, part.web_search_calls,
                    str(part.estimated_usd) if part.estimated_usd is not None and outcome != "error" else None,
                ))

    def agent_breakdown(self) -> list[dict]:
        """Lifetime usage for calls recorded after agent-level tracking was added."""
        with self.db.transaction() as q:
            rows = q.execute("""SELECT agent, model, SUM(calls) AS calls, SUM(input_tokens) AS input_tokens,
                SUM(cached_input_tokens) AS cached_input_tokens, SUM(cache_write_tokens) AS cache_write_tokens,
                SUM(output_tokens) AS output_tokens,
                SUM(web_search_calls) AS web_search_calls, COUNT(*) AS components,
                COUNT(estimated_usd) AS priced_components,
                COALESCE(SUM(CAST(estimated_usd AS DECIMAL(30, 8))), 0) AS estimated_usd
                FROM usage_agent_components GROUP BY agent, model ORDER BY agent, model""").fetchall()
        result = []
        for row in rows:
            item = dict(row)
            for key in ("calls", "input_tokens", "cached_input_tokens", "cache_write_tokens", "output_tokens", "web_search_calls"):
                item[key] = int(item[key] or 0)
            item["unpriced_components"] = int(item.pop("components")) - int(item.pop("priced_components"))
            item["estimated_usd"] = str(Decimal(str(item["estimated_usd"] or 0)))
            result.append(item)
        return result

    def report(self, days: int = 30) -> dict[str, object]:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        with self.db.transaction() as q:
            rows = q.execute("SELECT e.user_id, COALESCE(l.telegram_user_id, e.user_id) AS customer_id, "
                             "e.outcome, e.input_tokens, e.cached_input_tokens, e.cache_write_tokens, e.output_tokens, "
                             "e.web_search_calls, e.estimated_usd FROM usage_events e "
                             "LEFT JOIN customer_identity_links l ON l.website_user_id=e.user_id "
                             "WHERE e.occurred_at>=?", (since,)).fetchall()
            accounts = q.execute("SELECT c.user_id, c.registration_state, c.plan_code, c.plan_expires_at FROM customers c "
                                 "LEFT JOIN customer_identity_links l ON l.website_user_id=c.user_id "
                                 "WHERE l.website_user_id IS NULL").fetchall()
            now = datetime.now(timezone.utc)
            active_segments = {account["user_id"]: active_segment(q, account["user_id"], now) for account in accounts}
        known = [Decimal(row["estimated_usd"]) for row in rows if row["estimated_usd"] is not None]
        result_sets = sum(row["outcome"] == "results" for row in rows)
        plan_counts: dict[str, int] = {}
        for account in accounts:
            if account["registration_state"] != "complete":
                continue
            expiry = datetime.fromisoformat(account["plan_expires_at"]) if account["plan_expires_at"] else None
            segment = active_segments[account["user_id"]]
            plan = PLANS[segment["plan_code"]] if segment else active_plan(account["plan_code"], expiry)
            plan_counts[plan.code] = plan_counts.get(plan.code, 0) + 1
        return {
            "runs": len(rows), "users": len({row["customer_id"] for row in rows}),
            "registered_accounts": sum(plan_counts.values()), "active_plans": plan_counts,
            "result_sets": result_sets,
            "input_tokens": sum(row["input_tokens"] for row in rows),
            "cached_input_tokens": sum(row["cached_input_tokens"] for row in rows),
            "cache_write_tokens": sum(row["cache_write_tokens"] for row in rows),
            "output_tokens": sum(row["output_tokens"] for row in rows),
            "web_search_calls": sum(row["web_search_calls"] for row in rows),
            "estimated_usd": sum(known, Decimal(0)), "unpriced_runs": len(rows) - len(known),
            "estimated_usd_per_result": (
                sum(known, Decimal(0)) / result_sets if result_sets and len(known) == len(rows) else None
            ),
        }

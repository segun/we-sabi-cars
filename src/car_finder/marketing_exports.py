"""Send attributed website conversions to configured advertising platforms.

Only website events are exported. Telegram events remain in first-party
reporting, rather than being misrepresented as website events. Platform tokens
stay in the process environment and are never returned by the admin API.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
import os
import re
import time
from typing import Mapping

import httpx2

from car_finder.config import website_public_origin
from car_finder.database import Database
from car_finder.marketing import Marketing

log = logging.getLogger(__name__)
FIELDS = {
    "meta": ("META_PIXEL_ID", "META_CONVERSIONS_ACCESS_TOKEN"),
    "tiktok": ("TIKTOK_PIXEL_ID", "TIKTOK_EVENTS_ACCESS_TOKEN"),
    "snapchat": ("SNAP_PIXEL_ID", "SNAP_CONVERSIONS_ACCESS_TOKEN"),
}
EVENTS = {
    "meta": {"registration":"CompleteRegistration", "first_search":"Search", "purchase":"Purchase", "renewal":"Purchase"},
    "tiktok": {"registration":"CompleteRegistration", "first_search":"Search", "purchase":"Purchase", "renewal":"Purchase"},
    "snapchat": {"registration":"SIGN_UP", "first_search":"SEARCH", "purchase":"PURCHASE", "renewal":"PURCHASE"},
}


def platform_configuration(env: Mapping[str, str] = os.environ) -> dict[str, tuple[str, str]]:
    result = {}
    for platform, (id_key, token_key) in FIELDS.items():
        identifier, token = env.get(id_key, "").strip(), env.get(token_key, "").strip()
        if re.fullmatch(r"[A-Za-z0-9_-]{1,120}", identifier) and token and len(token) <= 4096:
            result[platform] = (identifier, token)
    return result


def configuration_status(env: Mapping[str, str] = os.environ) -> dict[str, bool]:
    configured = platform_configuration(env)
    return {platform: platform in configured for platform in FIELDS}


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MarketingExporter:
    def __init__(self, database: Database, website_public_url: str, *, env: Mapping[str, str] = os.environ):
        self.db = database
        Marketing(database)
        self.origin = website_public_origin(website_public_url)
        self.configuration = platform_configuration(env)

    def claim(self, *, now: datetime | None = None) -> dict | None:
        if not self.configuration:
            return None
        moment = (now or _now()).astimezone(timezone.utc)
        timestamp, cutoff = moment.isoformat(), (moment - timedelta(days=7)).isoformat()
        platforms = tuple(self.configuration)
        markers = ",".join("?" for _ in platforms)
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE marketing_exports SET status='retry', lease_until=NULL WHERE status='sending' AND lease_until<=?", (timestamp,))
            q.execute("""UPDATE marketing_exports SET status='expired', updated_at=?, last_error='expired'
                WHERE status IN ('pending','retry') AND event_id IN
                (SELECT event_id FROM marketing_events WHERE occurred_at<?)""", (timestamp, cutoff))
            row = q.execute(f"""SELECT x.event_id,x.platform,x.attempts,e.kind,e.channel,e.occurred_at,e.currency,e.amount,e.reversed,
                    v.landed_at,v.fbclid,v.ttclid,v.sccid,v.client_ip,v.user_agent
                FROM marketing_exports x JOIN marketing_events e ON e.event_id=x.event_id
                JOIN marketing_visits v ON v.visit_hash=e.visit_hash
                WHERE x.status IN ('pending','retry') AND x.next_attempt_at<=? AND x.platform IN ({markers})
                ORDER BY x.next_attempt_at,x.event_id LIMIT 1""" + self.db.for_update, (timestamp, *platforms)).fetchone()
            if not row:
                return None
            q.execute("UPDATE marketing_exports SET status='sending', attempts=attempts+1, lease_until=?, updated_at=? WHERE event_id=?",
                      ((moment + timedelta(minutes=2)).isoformat(), timestamp, row["event_id"]))
            return dict(row)

    def request(self, row: dict) -> tuple[str, dict, dict, dict]:
        platform, kind = row["platform"], row["kind"]
        identifier, token = self.configuration[platform]
        if row["channel"] != "website" or kind not in EVENTS[platform] or row["reversed"]:
            raise ValueError("unsupported")
        ip, user_agent = row["client_ip"], row["user_agent"]
        if not ip or not user_agent:
            raise ValueError("missing_matching_data")
        occurred = int(datetime.fromisoformat(row["occurred_at"]).timestamp())
        page = self.origin + "/chat"
        custom = {"currency":row["currency"], "value":float(Decimal(row["amount"]))} if kind in {"purchase", "renewal"} else {}
        if platform == "meta":
            user = {"client_ip_address":ip, "client_user_agent":user_agent}
            if row["fbclid"]:
                click_time = int(datetime.fromisoformat(row["landed_at"]).timestamp() * 1000)
                user["fbc"] = f"fb.1.{click_time}.{row['fbclid']}"
            event = {"event_name":EVENTS[platform][kind], "event_time":occurred, "event_id":row["event_id"],
                     "action_source":"website", "event_source_url":page, "user_data":user}
            if custom:
                event["custom_data"] = custom
            return f"https://graph.facebook.com/v25.0/{identifier}/events", {"Authorization":"Bearer " + token}, {}, {"data":[event]}
        if platform == "tiktok":
            user = {"ip":ip, "user_agent":user_agent}
            if row["ttclid"]:
                user["ttclid"] = row["ttclid"]
            event = {"event":EVENTS[platform][kind], "event_time":occurred, "event_id":row["event_id"],
                     "user":user, "page":{"url":page}}
            if custom:
                event["properties"] = custom
            return "https://business-api.tiktok.com/open_api/v1.3/event/track/", {"Access-Token":token}, {}, {
                "event_source":"web", "event_source_id":identifier, "data":[event]}
        user = {"client_ip_address":ip, "client_user_agent":user_agent}
        if row["sccid"]:
            user["sc_click_id"] = row["sccid"]
        event = {"event_name":EVENTS[platform][kind], "event_time":occurred, "event_id":row["event_id"],
                 "action_source":"WEB", "event_source_url":page, "user_data":user}
        if custom:
            event["custom_data"] = custom
        return f"https://tr.snapchat.com/v3/{identifier}/events", {}, {"access_token":token}, {"data":[event]}

    def finish(self, row: dict, error: str = "", *, now: datetime | None = None) -> None:
        moment = (now or _now()).astimezone(timezone.utc)
        if error == "unsupported":
            status, next_attempt = "skipped", moment
        elif error:
            status = "retry"
            next_attempt = moment + timedelta(seconds=min(3600, 60 * 2 ** min(int(row["attempts"]), 6)))
        else:
            status, next_attempt = "sent", moment
        with self.db.transaction(write=True) as q:
            q.execute("""UPDATE marketing_exports SET status=?, next_attempt_at=?, lease_until=NULL, last_error=?, updated_at=?
                WHERE event_id=? AND status='sending'""", (status, next_attempt.isoformat(), error[:40], moment.isoformat(), row["event_id"]))

    def clear_old_matching_data(self, *, now: datetime | None = None) -> None:
        # Conversion attribution lasts seven days and queued exports can take a
        # further seven days. Retain the campaign totals but discard the device
        # and click identifiers after that period.
        cutoff = ((now or _now()).astimezone(timezone.utc) - timedelta(days=15)).isoformat()
        with self.db.transaction(write=True) as q:
            q.execute("""UPDATE marketing_visits SET fbclid='',ttclid='',sccid='',client_ip='',user_agent=''
                WHERE landed_at<? AND (fbclid<>'' OR ttclid<>'' OR sccid<>'' OR client_ip<>'' OR user_agent<>'')""",
                      (cutoff,))

    async def send_one(self, client, row: dict) -> None:
        try:
            url, headers, params, payload = self.request(row)
            response = await client.post(url, headers=headers, params=params, json=payload)
            if not 200 <= response.status_code < 300:
                self.finish(row, f"http_{response.status_code}")
                return
            data = response.json()
            valid = ((row["platform"] == "meta" and data.get("events_received", 0) >= 1) or
                     (row["platform"] == "tiktok" and data.get("code") == 0) or
                     (row["platform"] == "snapchat" and data.get("status") == "VALID"))
            self.finish(row, "" if valid else "api_rejected")
        except ValueError as exc:
            code = str(exc) if str(exc) in {"unsupported", "missing_matching_data"} else "invalid_response"
            self.finish(row, code)
        except Exception:
            # HTTP exceptions may contain access tokens in URLs; never log them.
            self.finish(row, "network_error")

    async def run(self) -> None:
        last_cleanup = 0.0
        async with httpx2.AsyncClient(timeout=httpx2.Timeout(15.0, connect=5.0)) as client:
            while True:
                try:
                    if not last_cleanup or time.monotonic() - last_cleanup >= 86400:
                        await asyncio.to_thread(self.clear_old_matching_data)
                        last_cleanup = time.monotonic()
                    row = await asyncio.to_thread(self.claim)
                    if row:
                        await self.send_one(client, row)
                    else:
                        await asyncio.sleep(30)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("Ad conversion worker failed (%s)", type(exc).__name__)
                    await asyncio.sleep(30)

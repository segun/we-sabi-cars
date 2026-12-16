"""Remember each customer's delivered listings for future searches."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from car_finder.account_links import initialize_links, linked_counterpart, subscription_owner
from car_finder.database import Database
from car_finder.vin import normalize_vin

RECENT_IDENTIFIERS_LIMIT = 50
RECENT_IDENTIFIERS_CHAR_LIMIT = 4000
MANUAL_HISTORY_DAYS = 7


def _utc_now(value: datetime | None = None) -> datetime:
    value = value or datetime.now(timezone.utc)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def clean_listing_url(value: object) -> str | None:
    """Remove model-added Markdown citations without trusting a different URL."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    wrapped = re.fullmatch(r"\[[^\]\n]+\]\((https?://\S+)\)", text, re.IGNORECASE)
    if wrapped:
        text = wrapped.group(1)
    else:
        decorated = re.fullmatch(
            r"(https?://\S+)\s+\(\[[^\]\n]+\]\((https?://\S+)\)\)", text, re.IGNORECASE,
        )
        if decorated:
            primary, reference = decorated.groups()
            if not listing_url_key(primary) or listing_url_key(primary) != listing_url_key(reference):
                return None
            text = primary
    if not text or any(char.isspace() or ord(char) < 32 for char in text):
        return None
    return text


def listing_url_key(url: object) -> tuple[str, str, str] | None:
    """Compare listing URLs without discarding query parameters that identify a car."""
    url = clean_listing_url(url)
    if not url:
        return None
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().removeprefix("www.")
        if (parts.scheme.lower() not in ("http", "https") or not host or parts.username or parts.password
                or parts.port not in (None, 80, 443)):
            return None
        tracking_keys = {"ref", "referrer", "referrer_page", "fbclid", "gclid", "gbraid", "wbraid",
                         "msclkid", "_gl", "igshid", "srsltid", "mc_cid", "mc_eid"}
        query = urlencode(sorted(
            (key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if not key.lower().startswith("utm_") and key.lower() not in tracking_keys
        ))
        path = parts.path.rstrip("/") or "/"
        # Providers may encode parentheses in one citation but not another.
        path = re.sub(r"%28|%29", lambda match: "(" if match.group().lower() == "%28" else ")",
                      path, flags=re.IGNORECASE)
        if path == "/" and not query:
            return None
        return host, path, query
    except ValueError:
        return None


def listing_fingerprints(url: object, vin: object = None) -> set[str]:
    key = listing_url_key(url)
    if not key:
        return set()
    result = {sha256(("url:" + json.dumps(key, ensure_ascii=False)).encode()).hexdigest()}
    number = normalize_vin(vin) if isinstance(vin, str) else None
    if number:
        result.add(sha256(("vin:" + number).encode()).hexdigest())
    return result


class ListingHistory:
    def __init__(self, database: Database):
        self.db = database
        try:
            self.manual_history_days = int(os.environ.get("CAR_FINDER_MANUAL_HISTORY_DAYS", str(MANUAL_HISTORY_DAYS)))
            if self.manual_history_days < 1:
                raise ValueError
            self.manual_history_ttl = timedelta(days=self.manual_history_days)
            _ = _utc_now() - self.manual_history_ttl
        except (ValueError, OverflowError) as exc:
            raise ValueError("CAR_FINDER_MANUAL_HISTORY_DAYS must be a positive number of days") from exc
        initialize_links(database)
        with database.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS customer_sent_listings (
                user_id BIGINT NOT NULL, fingerprint VARCHAR(64) NOT NULL,
                listing_url TEXT NOT NULL, delivered_at VARCHAR(40) NOT NULL,
                PRIMARY KEY(user_id, fingerprint)
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_seen_identifiers (
                user_id BIGINT NOT NULL, fingerprint VARCHAR(64) NOT NULL,
                kind VARCHAR(8) NOT NULL, identifier TEXT NOT NULL, delivered_at VARCHAR(40) NOT NULL,
                PRIMARY KEY(user_id, fingerprint)
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_delivery_fingerprints (
                user_id BIGINT NOT NULL, search_type VARCHAR(16) NOT NULL, fingerprint VARCHAR(64) NOT NULL,
                listing_url TEXT NOT NULL, delivered_at VARCHAR(40) NOT NULL,
                PRIMARY KEY(user_id, search_type, fingerprint)
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_delivery_identifiers (
                user_id BIGINT NOT NULL, search_type VARCHAR(16) NOT NULL, fingerprint VARCHAR(64) NOT NULL,
                kind VARCHAR(8) NOT NULL, identifier TEXT NOT NULL, delivered_at VARCHAR(40) NOT NULL,
                PRIMARY KEY(user_id, search_type, fingerprint)
            )""")

    def owner(self, user_id: int) -> int:
        with self.db.transaction() as q:
            return subscription_owner(q, user_id)

    def snapshot(self, user_id: int, *, scheduled: bool = False,
                 now: datetime | None = None) -> tuple[set[str], list[str]]:
        with self.db.transaction() as q:
            other = linked_counterpart(q, user_id)
            search_type = "scheduled" if scheduled else "manual"
            cutoff = None if scheduled else (_utc_now(now) - self.manual_history_ttl).isoformat()
            expiry = " AND delivered_at > ?" if cutoff else ""
            params = (user_id, other if other is not None else user_id, search_type)
            rows = q.execute("SELECT fingerprint, listing_url FROM customer_delivery_fingerprints "
                             "WHERE user_id IN (?, ?) AND search_type=?" + expiry + " ORDER BY delivered_at DESC",
                             params + ((cutoff,) if cutoff else ())).fetchall()
        fingerprints = {row["fingerprint"] for row in rows}
        # Only a bounded sample goes into a model prompt; all identities are checked in code.
        urls: list[str] = []
        size = 0
        for row in rows:
            url = row["listing_url"]
            if url not in urls and len(url) <= 500 and size + len(url) <= 4000:
                urls.append(url)
                size += len(url)
                if len(urls) == 15:
                    break
        return fingerprints, urls

    def recent_identifiers(self, user_id: int, *, scheduled: bool = False,
                           now: datetime | None = None) -> tuple[list[str], list[str]]:
        """Return a bounded prompt sample; the full history is checked locally."""
        with self.db.transaction() as q:
            other = linked_counterpart(q, user_id)
            search_type = "scheduled" if scheduled else "manual"
            cutoff = None if scheduled else (_utc_now(now) - self.manual_history_ttl).isoformat()
            expiry = " AND delivered_at > ?" if cutoff else ""
            params = (user_id, other if other is not None else user_id, search_type)
            rows = q.execute("SELECT kind, identifier FROM customer_delivery_identifiers "
                             "WHERE user_id IN (?, ?) AND search_type=?" + expiry + " ORDER BY delivered_at DESC LIMIT ?",
                             params + ((cutoff,) if cutoff else ()) + (RECENT_IDENTIFIERS_LIMIT,)).fetchall()
        vins: list[str] = []
        urls: list[str] = []
        size = 0
        for row in rows:
            kind, value = row["kind"], row["identifier"]
            if not isinstance(value, str) or kind not in {"vin", "url"}:
                continue
            selected = vins if kind == "vin" else urls
            if value in selected or len(value) > 500 or size + len(value) > RECENT_IDENTIFIERS_CHAR_LIMIT:
                continue
            selected.append(value)
            size += len(value)
            if len(vins) + len(urls) >= RECENT_IDENTIFIERS_LIMIT:
                break
        return vins, urls

    def record(self, user_id: int, listings: list[dict[str, str]], *, scheduled: bool = False,
               now: datetime | None = None, query=None) -> None:
        if query is None:
            with self.db.transaction(write=True) as q:
                self.record(user_id, listings, scheduled=scheduled, now=now, query=q)
            return
        delivered_at = _utc_now(now).isoformat()
        search_type = "scheduled" if scheduled else "manual"
        for listing in listings:
            url = listing.get("url")
            fingerprints = listing_fingerprints(url, listing.get("vin"))
            if not fingerprints:
                continue
            for fingerprint in fingerprints:
                query.execute(self.db.ignore_insert + " INTO customer_delivery_fingerprints "
                              "(user_id, search_type, fingerprint, listing_url, delivered_at) VALUES (?, ?, ?, ?, ?)",
                              (user_id, search_type, fingerprint, url, delivered_at))
                query.execute("UPDATE customer_delivery_fingerprints SET listing_url=?, delivered_at=? "
                              "WHERE user_id=? AND search_type=? AND fingerprint=?",
                              (url, delivered_at, user_id, search_type, fingerprint))
            value = listing.get("vin")
            vin = normalize_vin(value) if isinstance(value, str) else None
            kind = "vin" if vin else "url"
            identifier = vin or clean_listing_url(url)
            fingerprint = (sha256(("vin:" + vin).encode()).hexdigest() if vin else
                           next(iter(listing_fingerprints(url))))
            query.execute(self.db.ignore_insert + " INTO customer_delivery_identifiers "
                          "(user_id, search_type, fingerprint, kind, identifier, delivered_at) VALUES (?, ?, ?, ?, ?, ?)",
                          (user_id, search_type, fingerprint, kind, identifier, delivered_at))
            query.execute("UPDATE customer_delivery_identifiers SET kind=?, identifier=?, delivered_at=? "
                          "WHERE user_id=? AND search_type=? AND fingerprint=?",
                          (kind, identifier, delivered_at, user_id, search_type, fingerprint))

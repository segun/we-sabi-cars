"""Remember delivered listings so recurring searches can find fresh matches."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from car_finder.account_links import initialize_links, linked_counterpart, subscription_owner
from car_finder.database import Database
from car_finder.vin import normalize_vin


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
        initialize_links(database)
        with database.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS customer_sent_listings (
                user_id BIGINT NOT NULL, fingerprint VARCHAR(64) NOT NULL,
                listing_url TEXT NOT NULL, delivered_at VARCHAR(40) NOT NULL,
                PRIMARY KEY(user_id, fingerprint)
            )""")

    def owner(self, user_id: int) -> int:
        with self.db.transaction() as q:
            return subscription_owner(q, user_id)

    def snapshot(self, user_id: int) -> tuple[set[str], list[str]]:
        with self.db.transaction() as q:
            other = linked_counterpart(q, user_id)
            rows = q.execute("SELECT fingerprint, listing_url FROM customer_sent_listings "
                             "WHERE user_id IN (?, ?) ORDER BY delivered_at DESC",
                             (user_id, other if other is not None else user_id)).fetchall()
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

    def record(self, user_id: int, listings: list[dict[str, str]], *, query=None) -> None:
        if query is None:
            with self.db.transaction(write=True) as q:
                self.record(user_id, listings, query=q)
            return
        now = datetime.now(timezone.utc).isoformat()
        for listing in listings:
            url = listing.get("url")
            for fingerprint in listing_fingerprints(url, listing.get("vin")):
                query.execute(self.db.ignore_insert + " INTO customer_sent_listings "
                              "(user_id, fingerprint, listing_url, delivered_at) VALUES (?, ?, ?, ?)",
                              (user_id, fingerprint, url, now))

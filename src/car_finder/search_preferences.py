"""Saved search locations, marketplace preferences and conversation state."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
import ipaddress
import json
import re
from urllib.parse import urlsplit

from car_finder.account_links import initialize_links
from car_finder.database import Database
from car_finder.markets import SearchMarket


def normalize_site(value: str) -> str | None:
    """Accept a website's DNS name or URL, without broadening subdomains."""
    value = value.strip()
    if not value or any(char.isspace() for char in value):
        return None
    try:
        parts = urlsplit(value if "://" in value else "https://" + value)
        if (parts.scheme.lower() not in {"http", "https"} or parts.username or parts.password
                or parts.port not in (None, 80, 443)):
            return None
        host = (parts.hostname or "").rstrip(".").lower().removeprefix("www.")
        host = host.encode("idna").decode("ascii")
        if not host or len(host) > 253:
            return None
        try:
            ipaddress.ip_address(host)
            return None
        except ValueError:
            pass
        labels = host.split(".")
        if (len(labels) < 2 or not re.fullmatch(r"[a-z]{2,63}|xn--[a-z0-9-]{2,59}", labels[-1])
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in labels)):
            return None
        return host
    except (ValueError, UnicodeError):
        return None


_SITE_PATTERN = re.compile(
    r"(?<![\w@.-])(?:https?://)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z]{2,63}|xn--[a-z0-9-]{2,59})(?::\d+)?(?:/[^\s,]*)?",
    re.IGNORECASE,
)


def sites_in_text(text: str) -> list[str]:
    """Find explicitly typed sites; preserve their order and remove duplicates."""
    result: list[str] = []
    for match in _SITE_PATTERN.finditer(text):
        site = normalize_site(match.group().rstrip(".;:!?)]}"))
        if site and site not in result:
            result.append(site)
    return result


def parse_site_list(value: str) -> list[str] | None:
    """Parse an explicit comma-separated list, rejecting partial/invalid entries."""
    parts = [part.strip() for part in value.split(",")]
    if not parts or any(not part for part in parts) or len(parts) > 30:
        return None
    sites = [normalize_site(part) for part in parts]
    if any(site is None for site in sites):
        return None
    return list(dict.fromkeys(sites))


def site_matches(host: str, site: str) -> bool:
    """A selected domain permits its subdomains, never a lookalike domain."""
    host = host.lower().rstrip(".")
    site = normalize_site(site)
    return bool(site and (host == site or host.endswith("." + site)))


@dataclass
class SearchContext:
    pending: str = ""
    market: dict | None = None
    market_origin: str = ""
    sites: list[str] | None = None  # None = not chosen; [] = unrestricted
    make: str | None = None
    model: str | None = None
    vehicle_description: str | None = None
    requirements: list[str] = field(default_factory=list)
    offer_location_default: bool = False
    offer_sites_default: bool = False
    needs_site_input: bool = False

    @classmethod
    def from_json(cls, value: str | None) -> "SearchContext":
        if not value:
            return cls()
        try:
            data = json.loads(value)
            return cls(**{key: data[key] for key in cls.__dataclass_fields__ if key in data})
        except (TypeError, ValueError):
            return cls()


class SearchPreferences:
    def __init__(self, database: Database):
        self.db = database
        initialize_links(database)
        with database.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS customer_search_locations (
                user_id BIGINT NOT NULL, location_key VARCHAR(64) NOT NULL,
                label VARCHAR(200) NOT NULL, market_json TEXT NOT NULL,
                is_default INTEGER NOT NULL DEFAULT 0, created_at VARCHAR(40) NOT NULL,
                PRIMARY KEY(user_id, location_key)
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_search_sites (
                user_id BIGINT NOT NULL, site VARCHAR(253) NOT NULL, created_at VARCHAR(40) NOT NULL,
                PRIMARY KEY(user_id, site)
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_search_settings (
                user_id BIGINT PRIMARY KEY, use_default_sites INTEGER NOT NULL DEFAULT 0
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_search_default_sites (
                user_id BIGINT NOT NULL, site VARCHAR(253) NOT NULL,
                PRIMARY KEY(user_id, site)
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_search_context (
                user_id BIGINT PRIMARY KEY, context_json TEXT NOT NULL
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_search_guard (
                user_id BIGINT PRIMARY KEY
            )""")
            q.execute("""CREATE TABLE IF NOT EXISTS customer_search_shared (
                website_user_id BIGINT PRIMARY KEY, telegram_user_id BIGINT NOT NULL
            )""")

    def lock_user(self, q, user_id: int) -> None:
        """Serialize preference changes with verified account linking."""
        q.execute(self.db.ignore_insert + " INTO customer_search_guard(user_id) VALUES (?)", (user_id,))
        q.execute("SELECT user_id FROM customer_search_guard WHERE user_id=?" + self.db.for_update,
                  (user_id,)).fetchone()

    def _effective_sites(self, q, user_id: int) -> tuple[int, list[str]]:
        setting = q.execute("SELECT use_default_sites FROM customer_search_settings WHERE user_id=?", (user_id,)).fetchone()
        mode = setting["use_default_sites"] if setting else 0
        if mode == 1:
            rows = q.execute("SELECT site FROM customer_search_sites WHERE user_id=?", (user_id,)).fetchall()
        elif mode == 2:
            rows = q.execute("SELECT s.site FROM customer_search_sites s INNER JOIN customer_search_default_sites d "
                             "ON s.user_id=d.user_id AND s.site=d.site WHERE s.user_id=?", (user_id,)).fetchall()
        else:
            rows = []
        return mode, [row["site"] for row in rows]

    def _merge_linked(self, q, website_id: int, telegram_id: int) -> None:
        """Preserve both lists; prefer Telegram defaults when both were set."""
        marker = q.execute("SELECT telegram_user_id FROM customer_search_shared WHERE website_user_id=?",
                           (website_id,)).fetchone()
        if marker:
            if marker["telegram_user_id"] != telegram_id:
                raise ValueError("Linked preference owner changed unexpectedly")
            return

        tg_location = q.execute("SELECT location_key FROM customer_search_locations WHERE user_id=? AND is_default=1",
                                (telegram_id,)).fetchone()
        locations = q.execute("SELECT * FROM customer_search_locations WHERE user_id=?", (website_id,)).fetchall()
        tg_mode, tg_defaults = self._effective_sites(q, telegram_id)
        web_mode, web_defaults = self._effective_sites(q, website_id)
        web_sites = q.execute("SELECT site, created_at FROM customer_search_sites WHERE user_id=?", (website_id,)).fetchall()

        for row in locations:
            q.execute(self.db.ignore_insert + " INTO customer_search_locations "
                      "(user_id, location_key, label, market_json, is_default, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                      (telegram_id, row["location_key"], row["label"], row["market_json"], row["created_at"]))
        if not tg_location:
            web_default = next((row for row in locations if row["is_default"]), None)
            if web_default:
                q.execute("UPDATE customer_search_locations SET is_default=1 WHERE user_id=? AND location_key=?",
                          (telegram_id, web_default["location_key"]))
        for row in web_sites:
            q.execute(self.db.ignore_insert + " INTO customer_search_sites(user_id, site, created_at) VALUES (?, ?, ?)",
                      (telegram_id, row["site"], row["created_at"]))

        mode, defaults = (tg_mode, tg_defaults) if tg_defaults else (web_mode, web_defaults)
        all_sites = {row["site"] for row in q.execute(
            "SELECT site FROM customer_search_sites WHERE user_id=?", (telegram_id,)).fetchall()}
        if not defaults:
            mode = 0
        elif mode == 1 and set(defaults) != all_sites:
            # Combining two lists must not silently broaden a search's selected sites.
            mode = 2
        q.execute(self.db.ignore_insert + " INTO customer_search_settings(user_id, use_default_sites) VALUES (?, 0)",
                  (telegram_id,))
        q.execute("UPDATE customer_search_settings SET use_default_sites=? WHERE user_id=?", (mode, telegram_id))
        q.execute("DELETE FROM customer_search_default_sites WHERE user_id=?", (telegram_id,))
        if mode == 2:
            for site in defaults:
                q.execute("INSERT INTO customer_search_default_sites(user_id, site) VALUES (?, ?)", (telegram_id, site))

        for table in ("customer_search_locations", "customer_search_sites", "customer_search_settings",
                      "customer_search_default_sites"):
            q.execute(f"DELETE FROM {table} WHERE user_id=?", (website_id,))
        q.execute("INSERT INTO customer_search_shared(website_user_id, telegram_user_id) VALUES (?, ?)",
                  (website_id, telegram_id))

    def _owner(self, q, user_id: int) -> int:
        self.lock_user(q, user_id)
        # On MySQL, use a current locking read here so its repeatable-read
        # snapshot is not created before we have acquired the shared owner lock.
        # Shared locks allow both channels to resolve the same link concurrently.
        link_lock = " LOCK IN SHARE MODE" if self.db.mysql else ""
        link = q.execute("SELECT website_user_id, telegram_user_id FROM customer_identity_links "
                         "WHERE website_user_id=? OR telegram_user_id=?" + link_lock, (user_id, user_id)).fetchone()
        if not link:
            return user_id
        website_id, telegram_id = link["website_user_id"], link["telegram_user_id"]
        if user_id != telegram_id:
            self.lock_user(q, telegram_id)
        self._merge_linked(q, website_id, telegram_id)
        return telegram_id

    def context(self, user_id: int) -> SearchContext:
        with self.db.transaction() as q:
            row = q.execute("SELECT context_json FROM customer_search_context WHERE user_id=?", (user_id,)).fetchone()
        return SearchContext.from_json(row["context_json"] if row else None)

    def save_context(self, user_id: int, context: SearchContext) -> None:
        value = json.dumps(asdict(context), ensure_ascii=False)
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + " INTO customer_search_context(user_id, context_json) VALUES (?, ?)",
                      (user_id, value))
            q.execute("UPDATE customer_search_context SET context_json=? WHERE user_id=?", (value, user_id))

    def clear_context(self, user_id: int) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM customer_search_context WHERE user_id=?", (user_id,))

    def locations(self, user_id: int) -> list[dict]:
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            rows = q.execute("SELECT * FROM customer_search_locations WHERE user_id=? ORDER BY created_at, location_key",
                             (user_id,)).fetchall()
        return [dict(row) for row in rows]

    def add_location(self, user_id: int, market: SearchMarket) -> bool:
        label = " ".join((market.user_location or "").split())
        if not label or len(label) > 200:
            raise ValueError("Please enter a location of at most 200 characters.")
        key = sha256(label.casefold().encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            result = q.execute(self.db.ignore_insert + " INTO customer_search_locations "
                "(user_id, location_key, label, market_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (user_id, key, label, market.model_dump_json(), now))
        return bool(result.rowcount)

    def default_location(self, user_id: int) -> SearchMarket | None:
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            row = q.execute("SELECT market_json FROM customer_search_locations WHERE user_id=? AND is_default=1",
                            (user_id,)).fetchone()
        return SearchMarket.model_validate_json(row["market_json"]) if row else None

    def set_default_location(self, user_id: int, key: str | None) -> bool:
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            if key is not None:
                row = q.execute("SELECT location_key FROM customer_search_locations WHERE user_id=? AND location_key=?",
                                (user_id, key)).fetchone()
                if not row:
                    return False
            q.execute("UPDATE customer_search_locations SET is_default=0 WHERE user_id=?", (user_id,))
            if key is not None:
                q.execute("UPDATE customer_search_locations SET is_default=1 WHERE user_id=? AND location_key=?",
                          (user_id, key))
        return True

    def remove_location(self, user_id: int, key: str) -> bool:
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            return bool(q.execute("DELETE FROM customer_search_locations WHERE user_id=? AND location_key=?",
                                  (user_id, key)).rowcount)

    def sites(self, user_id: int) -> list[str]:
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            rows = q.execute("SELECT site FROM customer_search_sites WHERE user_id=? ORDER BY created_at, site",
                             (user_id,)).fetchall()
        return [row["site"] for row in rows]

    def _lock_site_settings(self, q, user_id: int) -> int:
        # Serialize changes to the site's list and its default selection per user.
        q.execute(self.db.ignore_insert + " INTO customer_search_settings(user_id, use_default_sites) VALUES (?, 0)",
                  (user_id,))
        row = q.execute("SELECT use_default_sites FROM customer_search_settings WHERE user_id=?" +
                        self.db.for_update, (user_id,)).fetchone()
        return row["use_default_sites"]

    def add_sites(self, user_id: int, sites: list[str]) -> bool:
        added = False
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            self._lock_site_settings(q, user_id)
            for site in sites:
                normalized = normalize_site(site)
                if normalized is None:
                    raise ValueError("Enter valid website domains such as cars.com.")
                result = q.execute(self.db.ignore_insert + " INTO customer_search_sites(user_id, site, created_at) "
                                   "VALUES (?, ?, ?)", (user_id, normalized, datetime.now(timezone.utc).isoformat()))
                added = bool(result.rowcount) or added
        return added

    def remove_site(self, user_id: int, site: str) -> bool:
        return self.remove_sites(user_id, [site])

    def remove_sites(self, user_id: int, sites: list[str]) -> bool:
        normalized = [normalize_site(site) for site in sites]
        if not normalized or any(site is None for site in normalized):
            return False
        selected = set(normalized)
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            mode = self._lock_site_settings(q, user_id)
            saved = {row["site"] for row in q.execute(
                "SELECT site FROM customer_search_sites WHERE user_id=?", (user_id,)).fetchall()}
            if not selected.issubset(saved):
                return False
            for site in selected:
                q.execute("DELETE FROM customer_search_default_sites WHERE user_id=? AND site=?", (user_id, site))
                q.execute("DELETE FROM customer_search_sites WHERE user_id=? AND site=?", (user_id, site))
            remaining_defaults = q.execute(
                "SELECT site FROM customer_search_default_sites WHERE user_id=?", (user_id,)).fetchone()
            if (mode == 1 and selected == saved) or (mode == 2 and not remaining_defaults):
                q.execute("UPDATE customer_search_settings SET use_default_sites=0 WHERE user_id=?", (user_id,))
        return True

    def use_default_sites(self, user_id: int) -> bool:
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            row = q.execute("SELECT use_default_sites FROM customer_search_settings WHERE user_id=?", (user_id,)).fetchone()
        return bool(row and row["use_default_sites"])

    def default_sites(self, user_id: int) -> list[str]:
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            row = q.execute("SELECT use_default_sites FROM customer_search_settings WHERE user_id=?", (user_id,)).fetchone()
            mode = row["use_default_sites"] if row else 0
            if mode == 1:
                rows = q.execute("SELECT site FROM customer_search_sites WHERE user_id=? ORDER BY created_at, site",
                                 (user_id,)).fetchall()
            elif mode == 2:
                rows = q.execute("SELECT s.site FROM customer_search_sites s INNER JOIN customer_search_default_sites d "
                                 "ON s.user_id=d.user_id AND s.site=d.site WHERE s.user_id=? "
                                 "ORDER BY s.created_at, s.site", (user_id,)).fetchall()
            else:
                rows = []
        return [row["site"] for row in rows]

    def set_default_sites(self, user_id: int, enabled: bool) -> bool:
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            self._lock_site_settings(q, user_id)
            if enabled and not q.execute("SELECT site FROM customer_search_sites WHERE user_id=?", (user_id,)).fetchone():
                return False
            q.execute("DELETE FROM customer_search_default_sites WHERE user_id=?", (user_id,))
            q.execute("UPDATE customer_search_settings SET use_default_sites=? WHERE user_id=?", (int(enabled), user_id))
        return True

    def set_selected_default_sites(self, user_id: int, sites: list[str]) -> bool:
        normalized = [normalize_site(site) for site in sites]
        if not normalized or any(site is None for site in normalized):
            return False
        selected = set(normalized)
        with self.db.transaction(write=True) as q:
            user_id = self._owner(q, user_id)
            self._lock_site_settings(q, user_id)
            saved = {row["site"] for row in q.execute(
                "SELECT site FROM customer_search_sites WHERE user_id=?", (user_id,)).fetchall()}
            if not selected.issubset(saved):
                return False
            q.execute("DELETE FROM customer_search_default_sites WHERE user_id=?", (user_id,))
            for site in selected:
                q.execute("INSERT INTO customer_search_default_sites(user_id, site) VALUES (?, ?)", (user_id, site))
            q.execute("UPDATE customer_search_settings SET use_default_sites=2 WHERE user_id=?", (user_id,))
        return True

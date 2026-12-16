"""Administrator-controlled domains excluded from car search results."""

from datetime import datetime, timezone
import json
import re
from urllib.parse import urlsplit

from car_finder.database import Database
from car_finder.search_preferences import normalize_site, site_matches


def blocked_host(host: str, blocked_sites: list[str] | tuple[str, ...]) -> bool:
    """Match a domain and its subdomains without matching lookalikes."""
    normalized = normalize_site(host)
    return bool(normalized and any(site_matches(normalized, site) for site in blocked_sites))


def contains_blocked_url(text: object, blocked_sites: list[str] | tuple[str, ...]) -> bool:
    if not blocked_sites or not isinstance(text, str):
        return False
    for url in re.findall(r"https?://[^\s<>\"']+", text, re.IGNORECASE):
        try:
            if blocked_host(urlsplit(url).hostname or "", blocked_sites):
                return True
        except ValueError:
            continue
    return False


class SearchBlacklist:
    def __init__(self, database: Database):
        self.db = database
        with database.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS search_site_settings (
                setting_key VARCHAR(32) PRIMARY KEY, setting_value TEXT NOT NULL, updated_at VARCHAR(40) NOT NULL
            )""")

    def sites(self) -> list[str]:
        with self.db.transaction() as q:
            row = q.execute("SELECT setting_value FROM search_site_settings WHERE setting_key=?", ("blacklist",)).fetchone()
        if not row:
            return []
        sites = json.loads(row["setting_value"])
        if not isinstance(sites, list) or any(not isinstance(site, str) or normalize_site(site) != site for site in sites):
            raise ValueError("Invalid saved site blacklist")
        return sites

    def save(self, sites: object) -> list[str]:
        if not isinstance(sites, list) or len(sites) > 100:
            raise ValueError("Enter up to 100 sites")
        normalized = []
        for value in sites:
            if not isinstance(value, str) or len(value) > 2048 or not (site := normalize_site(value)):
                raise ValueError("Enter valid website domains or URLs")
            if site not in normalized:
                normalized.append(site)
        current = datetime.now(timezone.utc).isoformat()
        value = json.dumps(normalized)
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + " INTO search_site_settings(setting_key, setting_value, updated_at) VALUES (?, ?, ?)",
                      ("blacklist", value, current))
            q.execute("UPDATE search_site_settings SET setting_value=?, updated_at=? WHERE setting_key=?",
                      (value, current, "blacklist"))
        return normalized

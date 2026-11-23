"""Search-market selection and conservative checks on listing locations.

The bundled ISO and time-zone tables are public-domain IANA tzdb data.  They
help interpret common place names, but are not a complete gazetteer.  A place
we cannot relate to a market is left unverified instead of being assumed.
"""

from __future__ import annotations

from functools import lru_cache
from importlib.resources import files
import re
import unicodedata

from pydantic import BaseModel, Field
from typing import Literal


class SearchMarket(BaseModel):
    scope: Literal["market", "worldwide", "unknown"]
    # Quote the words the customer used, so the selection can be checked
    # against their messages rather than the model's previous answer.
    user_location: str | None
    country_code: str | None
    region: str | None
    city: str | None
    restricted_sites: list[str] = Field(default_factory=list)


def _normal(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold())
    plain = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", plain, flags=re.UNICODE))


def _contains(text: str, phrase: str) -> bool:
    phrase = _normal(phrase)
    return bool(phrase and f" {phrase} " in f" {_normal(text)} ")


_CANADIAN_PROVINCES = {
    "Alberta": "AB", "British Columbia": "BC", "Manitoba": "MB", "New Brunswick": "NB",
    "Newfoundland and Labrador": "NL", "Northwest Territories": "NT", "Nova Scotia": "NS",
    "Nunavut": "NU", "Ontario": "ON", "Prince Edward Island": "PE", "Quebec": "QC",
    "Saskatchewan": "SK", "Yukon": "YT",
}
_US_STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS",
    "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA",
    "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS", "Missouri": "MO", "Montana": "MT",
    "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM",
    "New York": "NY", "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK",
    "Oregon": "OR", "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC",
    "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT",
    "Virginia": "VA", "Washington": "WA", "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
    "District of Columbia": "DC",
}

# Short country names that aren't listed under their everyday spelling in tzdb.
_COUNTRY_ALIASES = {
    "united states": "US", "united states of america": "US", "usa": "US", "u s a": "US",
    "united kingdom": "GB", "great britain": "GB", "britain": "GB", "uk": "GB", "u k": "GB",
    "england": "GB", "scotland": "GB", "wales": "GB", "northern ireland": "GB",
    "united arab emirates": "AE", "uae": "AE", "u a e": "AE", "south korea": "KR",
    "ivory coast": "CI", "czechia": "CZ", "vietnam": "VN", "tanzania": "TZ",
}

_NIGERIAN_PLACES = {
    "lekki", "ikeja", "ikoyi", "victoria island", "ajah", "surulere", "yaba", "festac",
    "isolo", "ikota", "ibeju lekki", "abule egba", "alimosho", "amuwo odofin", "owerri", "warri", "asaba",
    "abeokuta", "port harcourt", "abuja", "ibadan", "enugu", "kano", "kaduna", "benin city",
}

# Localities and provinces commonly used in South African marketplace listings.
# "Durban" also exists in Manitoba; only "Durban Central" is unambiguous here.
_SOUTH_AFRICAN_PLACES = {
    "bredell", "cape town", "durban central", "kempton park", "meyerton", "robertsham",
}
_SOUTH_AFRICAN_REGIONS = {
    "eastern cape", "free state", "gauteng", "kwazulu natal", "limpopo",
    "mpumalanga", "northern cape", "western cape", "north west province",
}


@lru_cache(maxsize=1)
def _geography() -> tuple[dict[str, set[str]], dict[str, set[str]], set[str]]:
    root = files("car_finder").joinpath("data")
    countries: dict[str, set[str]] = {}
    cities: dict[str, set[str]] = {}
    codes: set[str] = set()
    for line in root.joinpath("iso3166.tab").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        code, name = line.split("\t", 1)
        codes.add(code)
        countries.setdefault(_normal(name), set()).add(code)
    for name, code in _COUNTRY_ALIASES.items():
        countries.setdefault(_normal(name), set()).add(code)
    for line in root.joinpath("zone.tab").read_text(encoding="utf-8").splitlines():
        if not line or line.startswith("#"):
            continue
        columns = line.split("\t")
        if len(columns) >= 3:
            city = _normal(columns[2].rsplit("/", 1)[-1].replace("_", " "))
            if len(city) >= 3:
                cities.setdefault(city, set()).add(columns[0])
    for name in _NIGERIAN_PLACES:
        cities.setdefault(_normal(name), set()).add("NG")
    for name in _SOUTH_AFRICAN_PLACES:
        cities.setdefault(_normal(name), set()).add("ZA")
    # The same city names also appear outside their better-known country.
    cities.setdefault("london", set()).add("CA")
    cities.setdefault("lagos", set()).add("PT")
    cities.setdefault("georgia", set()).add("US")
    cities.setdefault("durban", set()).update({"ZA", "CA"})
    return countries, cities, codes


def _region_countries(location: str) -> set[str]:
    result: set[str] = set()
    for code, regions in (("CA", _CANADIAN_PROVINCES), ("US", _US_STATES)):
        for name in regions:
            if _contains(location, name):
                result.add(code)
    # Province/state abbreviations must be uppercase and stand in an address
    # position; ordinary words such as "in" are not location evidence.
    address_codes = re.findall(r"(?:^|,\s*|\s+)([A-Z]{2})(?=\s*(?:,|\d|[A-Z]\d[A-Z]\b|$))", location)
    for abbreviation in address_codes:
        if abbreviation in _CANADIAN_PROVINCES.values():
            result.add("CA")
        if abbreviation in _US_STATES.values():
            result.add("US")
    if re.search(r"\b(?:lagos|ogun|oyo|rivers|edo|delta|akwa ibom|anambra|enugu|kano|kaduna|imo)\s+state\b",
                 location, re.IGNORECASE):
        result.add("NG")
    if any(_contains(location, name) for name in _SOUTH_AFRICAN_REGIONS):
        result.add("ZA")
    return result


def location_countries(location: str) -> set[str]:
    """Find plausible countries from the location text, never from a URL."""
    countries, cities, _ = _geography()
    explicit: set[str] = set()
    for name, codes in countries.items():
        if _contains(location, name):
            explicit.update(codes)
    regions = _region_countries(location)
    if explicit:
        if explicit == {"GE", "US"} and regions == {"US"} and _contains(location, "georgia"):
            return {"US"}
        # Country names and a contradictory state/province are not evidence of
        # either market.  Some names (e.g. Georgia) are also US state names.
        return explicit | regions if regions and not explicit.intersection(regions) else explicit
    if regions:
        return regions
    matches = [codes for name, codes in cities.items() if _contains(location, name)]
    if not matches:
        return set()
    # A neighborhood can disambiguate a city name shared by several countries
    # (for example, Surulere in Lagos, Nigeria). Contradictory places remain
    # ambiguous rather than being silently accepted.
    common = set.intersection(*matches)
    return common or set.union(*matches)


def valid_market(market: SearchMarket, user_messages: list[str]) -> bool:
    """Require an actual customer-supplied destination and a plausible country."""
    if market.scope == "unknown" or not market.user_location:
        return False
    if not any(_contains(text, market.user_location) for text in user_messages):
        return False
    if user_messages:
        latest = user_messages[-1].strip()
        # A location-only follow-up replaces the previous search destination;
        # a stale destination elsewhere in the conversation is insufficient.
        short_place = re.fullmatch(r"(?:(?:search|look)\s+(?:in|near|around)\s+|(?:in|near|around)\s+)?"
                                   r"[^\W\d_]+(?:[.'’\-][^\W\d_]+)*(?:[\s,]+[^\W\d_]+"
                                   r"(?:[.'’\-][^\W\d_]+)*){0,5}[.!]?", latest, re.IGNORECASE)
        residence_only = re.match(r"^(?:i\s+live\s+in|i(?:'m| am)\s+(?:based\s+)?in|my\s+home\s+is)\b",
                                  latest, re.IGNORECASE)
        if short_place and not residence_only and location_countries(latest):
            if not _contains(latest, market.user_location):
                return False
            if market.scope == "market":
                country = (market.country_code or "").upper()
                if country not in location_countries(latest):
                    return False
                _, cities, _ = _geography()
                mentioned_cities = {name for name, codes in cities.items()
                                    if country in codes and _contains(latest, name)}
                selected_places = [part for part in (market.city, market.region) if part]
                if mentioned_cities and not any(_contains(part, name) for part in selected_places
                                                for name in mentioned_cities):
                    return False
                region_table = (_CANADIAN_PROVINCES if country == "CA" else
                                _US_STATES if country == "US" else {})
                mentioned_regions = [name for name in region_table if _matches_part(latest, name, country)]
                if mentioned_regions and not any(_matches_part(part, name, country)
                                                 for part in selected_places for name in mentioned_regions):
                    return False
    if market.scope == "worldwide":
        return True
    country = (market.country_code or "").upper()
    if country not in _geography()[2]:
        return False
    candidates = location_countries(market.user_location)
    return not candidates or country in candidates


def _matches_part(location: str, part: str, country_code: str) -> bool:
    if _contains(location, part):
        return True
    table = _CANADIAN_PROVINCES if country_code == "CA" else _US_STATES if country_code == "US" else {}
    for name, abbreviation in table.items():
        if _normal(part) in {_normal(name), _normal(abbreviation)}:
            if _contains(location, name):
                return True
            return bool(re.search(rf"(?:^|,\s*|\s+){re.escape(abbreviation)}"
                                  r"(?=\s*(?:,|\d|[A-Z]\d[A-Z]\b|$))", location))
    return False


def listing_matches_market(location: str | None, market: SearchMarket) -> bool:
    if not location or not location.strip():
        return False
    countries = location_countries(location)
    if market.scope == "worldwide":
        return len(countries) == 1
    country = (market.country_code or "").upper()
    if not country or countries != {country}:
        return False
    return all(_matches_part(location, part, country) for part in (market.region, market.city) if part)


def marketplace(host: str) -> str:
    """Group subdomains of a marketplace, including common country suffixes."""
    parts = host.lower().rstrip(".").split(".")
    if len(parts) < 2:
        return host.lower()
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "net", "org"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


SOURCE_HINTS = {
    "NG": ("jiji.ng", "autochek.africa", "cars45.com"),
    "CA": ("autotrader.ca", "cargurus.ca"),
    "US": ("cars.com", "autotrader.com", "cargurus.com"),
    "ZA": ("autotrader.co.za", "cars.co.za"),
}

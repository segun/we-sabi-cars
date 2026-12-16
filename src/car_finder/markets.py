"""Customer-selected search markets and marketplace domain grouping."""

from __future__ import annotations

from functools import lru_cache
from importlib.resources import files
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, Field


class SearchMarket(BaseModel):
    scope: Literal["market", "worldwide", "unknown"]
    # Preserve the customer's words rather than using an invented destination.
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


@lru_cache(maxsize=1)
def _countries() -> tuple[dict[str, str], set[str]]:
    """Read the bundled ISO country table; it is not a city gazetteer."""
    names: dict[str, str] = {}
    for line in files("car_finder").joinpath("data/iso3166.tab").read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            code, name = line.split("\t", 1)
            names[_normal(name)] = code
    return names, set(names.values())


def _explicit_country_suffix(text: str) -> str | None:
    """Detect an explicitly written ISO country name, without guessing a locality's country."""
    value = _normal(text)
    matches = [(len(name), code) for name, code in _countries()[0].items()
               if value == name or value.endswith(" " + name)]
    return max(matches)[1] if matches else None


def valid_country_code(value: str) -> bool:
    return value.upper() in _countries()[1]


def valid_market(market: SearchMarket, user_messages: list[str]) -> bool:
    """Check the user's quoted destination and country code, not a hand-built place list."""
    if market.scope == "unknown" or not market.user_location:
        return False
    if not any(_contains(text, market.user_location) for text in user_messages):
        return False
    if market.scope == "worldwide":
        return True
    country = (market.country_code or "").upper()
    if not valid_country_code(country):
        return False
    explicit_country = _explicit_country_suffix(market.user_location)
    named_subdivision = (_normal(market.user_location) in _countries()[0] and
                         any(part and _normal(part) == _normal(market.user_location)
                             for part in (market.city, market.region)))
    if explicit_country and explicit_country != country and not named_subdivision:
        return False

    # A location-only follow-up must not silently keep the previous market or
    # discard a more specific city. The interpreter resolves its geography.
    if len(user_messages) > 1:
        latest = user_messages[-1].strip()
        residence = re.match(r"^(?:i\s+live\s+in|i(?:'m| am)\s+(?:based\s+)?in|my\s+home\s+is)\b",
                             latest, re.IGNORECASE)
        standalone = re.fullmatch(r"(?:(?:search|look)\s+(?:in|near|around)\s+|(?:in|near|around)\s+)?"
                                  r"[^\W\d_]+(?:[.'’\-][^\W\d_]+)*(?:[\s,]+[^\W\d_]+"
                                  r"(?:[.'’\-][^\W\d_]+)*){0,5}[.!]?", latest, re.IGNORECASE)
        search_request = re.match(r"^(?:find|show|get|i\s+(?:want|need|am|would)|can|could|please)\b",
                                  latest, re.IGNORECASE)
        country_only = _normal(latest) in _countries()[0]
        looks_like_place = country_only or "," in latest or bool(re.match(r"^(?:in|near|around)\s+", latest, re.I))
        if standalone and looks_like_place and not residence and not search_request and _explicit_country_suffix(latest):
            stripped = re.sub(r"^(?:(?:search|look)\s+(?:in|near|around)\s+|(?:in|near|around)\s+)",
                              "", latest, flags=re.IGNORECASE)
            if _normal(stripped) != _normal(market.user_location):
                return False
    return True


def marketplace(host: str) -> str:
    """Group subdomains of a marketplace, including common country suffixes."""
    parts = host.lower().rstrip(".").split(".")
    if len(parts) < 2:
        return host.lower()
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in {"co", "com", "net", "org"}:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])

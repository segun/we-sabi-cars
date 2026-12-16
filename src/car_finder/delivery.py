"""Persist a reply until Telegram or the website accepts it."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
import json
import re
from urllib.parse import urlsplit


def remove_listing_citation(text: str, url: str) -> str:
    """Remove a repeated link to a listing while keeping its useful details."""
    if not text or not url or url not in text:
        return text
    target = re.escape(url)
    target_link = r"(?:\[" + target + r"\]\s*\\?\(\s*" + target + r"\s*\\?\)|" + target + r")"
    # Search models sometimes add the listing as a Markdown citation, even
    # though the application supplies the same link at the end of the item.
    text = re.sub(r"\(\s*\[[^\]\n]+\]\s*\\?\(\s*" + target_link + r"\s*\\?\)\s*\)", "", text)
    def label(match):
        value = match.group(1)
        try:
            host = (urlsplit(url).hostname or "").removeprefix("www.")
        except ValueError:
            host = ""
        return "" if value.strip().lower().removeprefix("www.") in {
            host, "source", "link", "listing", "view listing",
        } else value
    text = re.sub(r"\[([^\]\n]+)\]\s*\\?\(\s*" + target + r"\s*\\?\)", label, text)
    text = re.sub(r"\(\s*" + target + r"\s*\)", "", text)
    text = re.sub(target + r"(?![^\s),.!?<>\\])", "the listing", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def clean_listing_citations(text: str, listings: list[dict[str, str]]) -> str:
    """Clean duplicate citations in existing replies without modifying stored data."""
    lines = text.split("\n")
    urls = {item.get("url") for item in listings if isinstance(item, dict) and isinstance(item.get("url"), str)}
    # Only clean URLs whose dedicated listing link is present in this part.
    urls.intersection_update(line.strip() for line in lines)
    for index, line in enumerate(lines):
        if line.strip() in urls:
            continue
        for url in urls:
            line = remove_listing_citation(line, url)
        lines[index] = line
    return "\n".join(lines)


def legacy_listing_urls(text: str) -> list[str]:
    """Recover standalone listing URLs from older saved search replies."""
    _, marker, body = text.partition("Here are the listings I found:\n\n")
    if not marker:
        return []
    headings = list(re.finditer(r"(?m)^\d+\. ", body))
    urls = []
    for index, heading in enumerate(headings):
        block = body[heading.start():headings[index + 1].start() if index + 1 < len(headings) else len(body)]
        matches = re.findall(r"(?m)^https?://[^\s<>\"']+$", block)
        if not matches:
            continue
        url = matches[-1]
        try:
            parts = urlsplit(url)
            if parts.hostname and not parts.username and not parts.password:
                urls.append(url)
        except ValueError:
            continue
    return urls


# Exact fragments of the former automatic replies. Keep the original records for reconciliation.
_RETIRED_PAYMENT_TEXT = (
    "Use this exact payment narration/reference:", "After paying, send /paid ",
    "Choose a plan for bank transfer:", "Use /pay for bank-transfer details",
    "Paid plans are prepaid by bank transfer", "Send /pay for the available bank-transfer options.",
    "Telegram Stars", "/stars_tier1_weekly", "Purchase terms accepted. Send /stars",
)


@dataclass(frozen=True)
class Delivery:
    text: str
    reservation_id: str | None = None
    vin_reservation_id: str | None = None
    listings: list[dict[str, str]] = field(default_factory=list)
    scheduled: bool = False
    # Preserve part offsets for replies queued before listing photos were removed.
    legacy_photo_count: int = field(default=0, repr=False)

    def serialize(self) -> str:
        return json.dumps({"delivery_version": 1, "text": self.text,
                           "reservation_id": self.reservation_id,
                           "vin_reservation_id": self.vin_reservation_id,
                           "listings": self.listings, "scheduled": self.scheduled,
                           "legacy_photo_count": self.legacy_photo_count}, ensure_ascii=False)

    @classmethod
    def deserialize(cls, value: str, *, retired_reply: Callable[[], str] | None = None) -> "Delivery":
        delivery = cls(value)  # Older pending replies used plain text.
        invoice = None
        try:
            data = json.loads(value)
            if isinstance(data, dict) and data.get("delivery_version") == 1:
                old_photos = data.get("photos", [])
                photo_count = len(old_photos) if isinstance(old_photos, list) else 0
                stored_count = data.get("legacy_photo_count", 0)
                if type(stored_count) is int and 0 <= stored_count <= 100:
                    photo_count = max(photo_count, stored_count)
                invoice = data.get("invoice")
                delivery = cls(text=data["text"], reservation_id=data.get("reservation_id"),
                               vin_reservation_id=data.get("vin_reservation_id"), listings=data.get("listings", []),
                               scheduled=data.get("scheduled", False), legacy_photo_count=photo_count)
        except (ValueError, KeyError, TypeError):
            pass
        if (retired_reply and not delivery.reservation_id and not delivery.vin_reservation_id
                and (invoice or any(marker in delivery.text for marker in _RETIRED_PAYMENT_TEXT))):
            return cls(retired_reply(), legacy_photo_count=delivery.legacy_photo_count)
        return delivery


def retain_listings(delivery: Delivery, positions: list[int]) -> Delivery | None:
    """Remove newly repeated listings from a standard rendered search reply."""
    marker = "Here are the listings I found:\n\n"
    header, separator, body = delivery.text.partition(marker)
    if not separator or not positions:
        return None
    headings = list(re.finditer(r"(?m)^(\d+)\. ", body))
    if len(headings) != len(delivery.listings) or [int(item.group(1)) for item in headings] != list(
            range(1, len(delivery.listings) + 1)):
        return None
    blocks = []
    suffix = ""
    for index, listing in enumerate(delivery.listings):
        if not isinstance(listing, dict) or not isinstance(listing.get("url"), str):
            return None
        chunk = body[headings[index].start():headings[index + 1].start() if index + 1 < len(headings) else len(body)]
        link = re.search(r"(?m)^" + re.escape(listing["url"]) + r"$", chunk)
        if not link:
            return None
        blocks.append(chunk[:link.end()])
        trailing = chunk[link.end():]
        if index + 1 < len(headings) and trailing.strip():
            return None
        if index + 1 == len(headings):
            suffix = trailing
    count = len(positions)
    header, replacements = re.subn(r"(?m)^Found: \d+ listings?$", f"Found: {count} listing{'s' if count != 1 else ''}",
                                   header, count=1)
    if replacements != 1:
        return None
    kept = [re.sub(r"^\d+\. ", f"{number}. ", blocks[index], count=1)
            for number, index in enumerate(positions, 1)]
    return replace(delivery, text=header + marker + "\n\n".join(kept) + suffix,
                   listings=[delivery.listings[index] for index in positions])

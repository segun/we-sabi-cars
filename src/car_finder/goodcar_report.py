"""Summarise GoodCar's comprehensive vehicle history response for Telegram."""

from __future__ import annotations

import re
import html
from html.parser import HTMLParser
from typing import Any

from car_finder.vin import normalize_vin
from car_finder.report_proxy import share_report_id


class _TextOnly(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def clean_provider_text(value: object) -> str:
    text = html.unescape(str(value))
    if re.search(r"</?[a-zA-Z][^>]*>", text):
        parser = _TextOnly()
        parser.feed(text)
        text = " ".join(parser.parts)
    text = re.sub(r"(?i)(?:https?://)?(?:www\.)?goodcars?\.com\S*", "", text)
    return " ".join(text.split())


def _value(value: object, *, limit: int = 300) -> str | None:
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    text = clean_provider_text(value)
    if not text or text in {"-", "--"}:
        return None
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _declared_vins(content: dict[str, Any]) -> list[str]:
    values = []
    for section_name in ("section_accidents", "section_market_values", "section_vehicle_inspection"):
        vin = _mapping(content.get(section_name)).get("vin")
        if isinstance(vin, str) and vin.strip():
            values.append(vin)
    criteria = _mapping(content.get("main")).get("searchCriteria")
    if isinstance(criteria, str):
        match = re.search(r"\bVIN\s*[:#-]?\s*([A-HJ-NPR-Z0-9]{17})(?![A-Z0-9])", criteria, re.I)
        if match:
            values.append(match.group(1))
    return values


def matches_vin(vin: str, content: dict[str, Any]) -> bool:
    """Compare the report-level VINs, not historical VINs within individual events."""
    return all(normalize_vin(value) == vin for value in _declared_vins(content))


def has_report_content(content: dict[str, Any]) -> bool:
    """Do not charge a customer's daily allowance for empty section placeholders."""
    if share_report_id(content.get("sharableReportLink")):
        return True
    mileage = _value(_mapping(content.get("section_mileage")).get("lastReportedMileage"))
    if mileage and mileage.casefold() not in {"n/a", "na", "no data", "not available", "unknown"}:
        return True
    for key, record_key in (
        ("section_title_issues", "problemCheckRows"), ("section_title", "ownerships"),
        ("section_junk", "junkAndSalvageRecords"), ("section_loss", "insurersRecords"),
        ("section_sales", "salesHistoryRecords"), ("section_recalls", "recallRecords"),
    ):
        section = _mapping(content.get(key))
        if section.get("isNoHit") is True or section.get("hasAamvaResults") is True:
            return True
        if isinstance(section.get(record_key), list) and section[record_key]:
            return True
    accidents = _mapping(content.get("section_accidents"))
    accident_data = _mapping(accidents.get("aamvaAccidents"))
    return bool(accidents.get("isNoHit") is True or accident_data.get("hasAamvaResults") is True
                or accident_data.get("accidentsRows"))


def _event(record: object) -> str:
    if not isinstance(record, dict):
        return _value(record) or "Record returned; see the full report."
    pairs = []
    for key, value in record.items():
        if isinstance(value, (dict, list, bool)) or value is None:
            continue
        normalized = str(key).lower().replace("_", "")
        if (normalized in {"vin", "authorization", "apikey", "accesstoken", "password"}
                or normalized.endswith(("url", "link", "image"))):
            continue
        text = _value(value, limit=200)
        if text:
            label = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", clean_provider_text(key)).replace("_", " ")
            pairs.append(f"{label.capitalize()}: {text}")
    return " | ".join(pairs) or "Record returned; see the full report."


def _list_records(lines: list[str], records: list, *, has_link: bool) -> None:
    shown = records[:5] if has_link else records
    lines.extend("• " + _event(record) for record in shown)
    if len(records) > len(shown):
        lines.append(f"• {len(records) - len(shown)} more; see the full report.")


def _risk_records(lines: list[str], label: str, section: object, record_key: str, *, has_link: bool) -> None:
    if not isinstance(section, dict):
        lines.append(f"{label}: Not included in this response.")
        return
    records = section.get(record_key)
    if isinstance(records, list) and records:
        lines.append(f"{label}: {len(records)} record(s) returned.")
        _list_records(lines, records, has_link=has_link)
    elif section.get("isNoHit") is True or isinstance(records, list):
        lines.append(f"{label}: No records returned.")
    else:
        lines.append(f"{label}: Details not available in this response.")


def render_comprehensive_report(vin: str, content: dict[str, Any], *, report_url: str | None = None) -> str:
    """Return a compact summary with our own report link, when available."""
    main = _mapping(content.get("main"))
    vehicle = _mapping(main.get("vehicleDataRaw"))
    link = report_url
    lines = [f"VIN history report: {vin}", "U.S. vehicle history records"]

    vehicle_name = " ".join(part for key in ("year", "make", "model") if (part := _value(vehicle.get(key))))
    vehicle_name = vehicle_name or _value(_mapping(main.get("reportFor")).get("text"))
    if vehicle_name:
        lines.append(f"Vehicle: {vehicle_name}")
    if date := _value(main.get("searchDate")):
        lines.append(f"Report date: {date}")

    mileage = _mapping(content.get("section_mileage"))
    if last_mileage := _value(mileage.get("lastReportedMileage")):
        lines.append(f"Last title-reported mileage: {last_mileage} (unit not specified)")
    owners = _mapping(content.get("section_title_ownership_history"))
    if (count := owners.get("totalOwnersCount")) is not None and not isinstance(count, (dict, list, bool)):
        lines.append(f"Reported owners: {count}")

    lines.append("")
    issues = _mapping(content.get("section_title_issues"))
    if issues:
        rows = issues.get("problemCheckRows")
        if isinstance(rows, list):
            flagged = [row for row in rows if isinstance(row, dict) and
                       str(row.get("description") or "").strip().casefold().rstrip(". ") not in
                       {"no problems reported", "no problem reported"}]
            count = issues.get("itemsCount")
            if flagged:
                lines.append(f"Title checks requiring attention: {len(flagged)} record(s).")
                _list_records(lines, flagged, has_link=bool(link))
            elif count == 0 and issues.get("hasAamvaResults") is not False:
                lines.append("Title issues: No issues returned by the provider.")
            elif count:
                lines.append(f"Title issues: {count} reported; see the full report for details.")
            else:
                lines.append("Title issues: Details not available in this response.")
        else:
            lines.append("Title issues: Details not available in this response.")
    else:
        lines.append("Title issues: Not included in this response.")

    accidents = _mapping(content.get("section_accidents"))
    if accidents:
        accident_data = _mapping(accidents.get("aamvaAccidents"))
        rows = accident_data.get("accidentsRows")
        if isinstance(rows, list) and rows:
            lines.append(f"Accidents: {len(rows)} record(s) returned.")
            _list_records(lines, rows, has_link=bool(link))
        elif accidents.get("isNoHit") is True or isinstance(rows, list):
            lines.append("Accidents: No records returned.")
        else:
            lines.append("Accidents: Details not available in this response.")
    else:
        lines.append("Accidents: Not included in this response.")
    _risk_records(lines, "Junk/salvage", content.get("section_junk"), "junkAndSalvageRecords", has_link=bool(link))
    _risk_records(lines, "Total loss", content.get("section_loss"), "insurersRecords", has_link=bool(link))

    for section_name, label, record_key in (
        ("section_title", "Title records", "ownerships"),
        ("section_sales", "Sale records", "salesHistoryRecords"),
        ("section_recalls", "Recall records", "recallRecords"),
    ):
        section = _mapping(content.get(section_name))
        records = section.get(record_key)
        if isinstance(records, list):
            suffix = "; open status not confirmed" if section_name == "section_recalls" and records else ""
            lines.append(f"{label}: {len(records)} returned{suffix}.")

    if link:
        lines.extend(("", "Full report: " + link))
    else:
        lines.extend(("", "A full report link was not available in this response."))
    lines.append("\nRecords and coverage vary. Missing records do not prove a clean history; "
                 "verify the VIN and arrange an independent inspection.")
    return "\n".join(lines)

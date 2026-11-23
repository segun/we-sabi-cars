"""On-demand VinAudit vehicle-history checks and report ID reuse."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any

import httpx2

from car_finder.database import Database

log = logging.getLogger(__name__)


def normalize_vin(value: str) -> str | None:
    """Validate the standard VIN alphabet without requiring a North American checksum."""
    value = value.strip()
    if not value.isascii():
        return None
    value = value.upper()
    return value if re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", value) else None


class VinCheckError(Exception):
    """An intentionally safe error message for the customer."""


class VinCheckResult(str):
    """A provider response that distinguishes a report from an error or empty result."""

    def __new__(cls, text: str, *, has_report: bool):
        result = super().__new__(cls, text)
        result.has_report = has_report
        return result


class VinReportIds:
    """Persist provider report IDs before ordering so retries reuse the same report."""

    def __init__(self, database: Database, reuse_days: int = 30):
        self.db = database
        self.reuse_days = reuse_days
        with self.db.transaction(write=True) as q:
            q.execute("""CREATE TABLE IF NOT EXISTS vin_report_ids (
                vin VARCHAR(17) NOT NULL, mode VARCHAR(4) NOT NULL,
                report_id VARCHAR(100) NOT NULL, created_at VARCHAR(40) NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (vin, mode)
            )""")

    def _current(self, row, now: datetime) -> bool:
        if not row:
            return False
        try:
            created = datetime.fromisoformat(row["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            return created + timedelta(days=self.reuse_days) > now
        except (ValueError, TypeError):
            return False

    def get(self, vin: str, mode: str, now: datetime | None = None) -> tuple[str, bool] | None:
        now = now or datetime.now(timezone.utc)
        with self.db.transaction() as q:
            row = q.execute("SELECT report_id, created_at, completed FROM vin_report_ids WHERE vin=? AND mode=?",
                            (vin, mode)).fetchone()
        return (row["report_id"], bool(row["completed"])) if self._current(row, now) else None

    def remember(self, vin: str, mode: str, report_id: str, now: datetime | None = None) -> tuple[str, bool]:
        now = now or datetime.now(timezone.utc)
        with self.db.transaction(write=True) as q:
            q.execute(self.db.ignore_insert + " INTO vin_report_ids(vin, mode, report_id, created_at) VALUES (?, ?, ?, ?)",
                      (vin, mode, report_id, now.isoformat()))
            row = q.execute("SELECT report_id, created_at, completed FROM vin_report_ids WHERE vin=? AND mode=?" + self.db.for_update,
                            (vin, mode)).fetchone()
            if self._current(row, now):
                return row["report_id"], bool(row["completed"])
            q.execute("UPDATE vin_report_ids SET report_id=?, created_at=?, completed=0 WHERE vin=? AND mode=?",
                      (report_id, now.isoformat(), vin, mode))
            return report_id, False

    def mark_complete(self, vin: str, mode: str, report_id: str) -> None:
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE vin_report_ids SET completed=1 WHERE vin=? AND mode=? AND report_id=?",
                      (vin, mode, report_id))


def _success(value: object) -> bool:
    return value is True or value == 1 or (isinstance(value, str) and value.lower() in {"1", "true"})


def _error(body: dict[str, Any]) -> VinCheckError:
    code = str(body.get("error") or "").strip().lower().replace(" ", "_")
    if code in {"invalid_vin", "invalidvin"}:
        return VinCheckError("The history provider could not validate this VIN. Please check it with the seller.")
    if code in {"no_records", "not_found", "no_data"}:
        return VinCheckError("The history provider has no report for this VIN. That does not mean the vehicle has a clean history.")
    if code in {"not_ready", "pending", "incomplete_report"}:
        return VinCheckError("The VIN report is still being prepared. Please try the same /vin command again shortly.")
    return VinCheckError("The VIN history service is temporarily unavailable. Please try again later or contact /admin.")


def _label(value: str) -> str:
    return value.replace("_", " ").replace("-", " ").strip().capitalize()


def _scalar(value: object) -> str:
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value).strip()


def _record_details(record: dict[str, Any]) -> str:
    parts = []
    for key, value in record.items():
        if value is None or value == "" or isinstance(value, (dict, list)):
            continue
        parts.append(f"{_label(key)}: {_scalar(value)}")
    return " | ".join(parts) or "Record returned without details"


def render_vin_report(vin: str, report: dict[str, Any]) -> str:
    """Show returned records without treating missing coverage as a clean result."""
    lines = [f"VIN history report: {vin}", "Source: VinAudit (U.S. vehicle history records)"]
    if report.get("date"):
        lines.append(f"Report date: {_scalar(report['date'])}")
    clean = report.get("clean")
    if clean is False or clean == 0 or (isinstance(clean, str) and clean.lower() in {"false", "0"}):
        lines.append("Provider flagged title-brand, salvage or insurance records.")
    elif clean is True or clean == 1 or (isinstance(clean, str) and clean.lower() in {"true", "1"}):
        lines.append("Provider did not flag title-brand, salvage or insurance records.")
    attributes = report.get("attributes") or report.get("specs")
    if isinstance(attributes, dict) and attributes:
        lines.append("\nVehicle details:")
        for key, value in attributes.items():
            if key.lower() == "vin" or value is None or value == "" or isinstance(value, (dict, list)):
                continue
            lines.append(f"{_label(key)}: {_scalar(value)}")

    categories = (
        ("titles", "Title and odometer records"), ("checks", "Title brands"),
        ("jsi", "Junk, salvage and insurance records"), ("salvage", "Salvage auction records"),
        ("accidents", "Accident records"), ("thefts", "Theft records"),
        ("lien", "Lien, impound and export records"), ("sale", "Sale records"),
        ("recalls", "Recall records"),
    )
    included = 0
    for key, label in categories:
        records = report.get(key)
        if not isinstance(records, list):
            continue
        included += 1
        if not records:
            lines.append(f"\n{label}: No records returned.")
            continue
        lines.append(f"\n{label} ({len(records)}):")
        for number, record in enumerate(records, 1):
            detail = _record_details(record) if isinstance(record, dict) else _scalar(record)
            lines.append(f"{number}. {detail}")
    if not included:
        lines.append("\nThe provider did not include detailed history records in this response.")
    lines.append("\nRecords and coverage vary by vehicle and provider. Missing records do not prove a clean history; "
                 "verify the VIN and arrange an independent inspection.")
    return "\n".join(lines)


class VinAuditClient:
    """Use the documented query and pullreport endpoints over HTTPS."""

    def __init__(self, database: Database, api_key: str, username: str, password: str, *,
                 test_mode: bool = False, reuse_days: int = 30, client: httpx2.AsyncClient | None = None):
        self.ids = VinReportIds(database, reuse_days)
        self._credentials = {"key": api_key, "user": username, "pass": password, "format": "json"}
        self._mode = "test" if test_mode else "live"
        if test_mode:
            self._credentials["mode"] = "test"
        self._client = client or httpx2.AsyncClient(timeout=httpx2.Timeout(45.0, connect=10.0))
        self._owns_client = client is None
        # A fixed set of locks prevents duplicate simultaneous requests in this process.
        self._locks = [asyncio.Lock() for _ in range(64)]

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _request(self, endpoint: str, **params: str) -> dict[str, Any]:
        try:
            response = await self._client.post("https://api.vinaudit.com/v2/" + endpoint,
                                               data={**self._credentials, **params})
            log.debug("VinAudit response received", extra={"details": {"endpoint": endpoint, "status": response.status_code}})
            if response.status_code >= 400:
                raise VinCheckError("The VIN history service is temporarily unavailable. Please try again later or contact /admin.")
            body = response.json()
        except (httpx2.HTTPError, ValueError):
            # Do not leak credentials, provider responses, or request URLs to users or logs.
            raise VinCheckError("The VIN history service is temporarily unavailable. Please try again later or contact /admin.") from None
        if not isinstance(body, dict):
            raise VinCheckError("The VIN history service returned an invalid response. Please try again later.")
        if not _success(body.get("success")):
            log.warning("VinAudit returned an unsuccessful result", extra={"details": {"endpoint": endpoint}})
            raise _error(body)
        return body

    async def check(self, vin: str, *, request_id: str | None = None) -> str:
        vin = normalize_vin(vin)
        if not vin:
            raise VinCheckError("Please provide a 17-character VIN using /vin VIN. VINs cannot contain I, O or Q.")
        log.info("VIN history check started", extra={"details": {"provider": "VinAudit", "vin": vin, "mode": self._mode}})
        async with self._locks[hash(vin) % len(self._locks)]:
            existing = self.ids.get(vin, self._mode)
            log.debug("VIN history cache checked", extra={"details": {"reused": bool(existing)}})
            if not existing:
                query = await self._request("query", vin=vin)
                returned_vin = query.get("vin")
                if returned_vin and normalize_vin(str(returned_vin)) != vin:
                    raise VinCheckError("The VIN history service returned a mismatched VIN. Please try again later.")
                report_id = str(query.get("id") or "")
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", report_id):
                    raise VinCheckError("The VIN history service returned an invalid report ID. Please try again later.")
                # Save before the potentially billable call, including if it times out.
                existing = self.ids.remember(vin, self._mode, report_id)
            report_id, completed = existing
            report = (await self._request("report", id=report_id) if completed
                      else await self._request("pullreport", id=report_id, vin=vin))
            if normalize_vin(str(report.get("vin") or "")) != vin:
                raise VinCheckError("The VIN history service returned a mismatched VIN. Please try again later.")
            if not completed:
                self.ids.mark_complete(vin, self._mode, report_id)
            rendered = render_vin_report(vin, report)
            log.info("VIN history check completed", extra={"details": {"provider": "VinAudit", "reused": completed}})
            return "TEST DATA — not a real vehicle history report.\n\n" + rendered if self._mode == "test" else rendered

"""GoodCar VIN checks, with durable protection against automatic retries."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx2

from car_finder.database import Database
from car_finder.goodcar_report import has_report_content, matches_vin, render_comprehensive_report
from car_finder.vin import VinCheckError, VinCheckResult, normalize_vin

log = logging.getLogger(__name__)

NO_DETAILS = ("GoodCar did not return vehicle history details for this VIN. "
              "This does not mean that the vehicle has a clean history.")
UNAVAILABLE = "The VIN history service is temporarily unavailable. Please contact /admin."
UNCERTAIN = ("GoodCar did not return a complete response. This request may have used a credit. "
             "Please contact /admin before requesting the same report again.")


class GoodCarRequests:
    """Remember an update before sending it so a bot restart cannot order twice."""

    def __init__(self, database: Database):
        self.db = database
        response_type = "LONGTEXT" if self.db.mysql else "TEXT"
        with self.db.transaction(write=True) as q:
            q.execute(f"""CREATE TABLE IF NOT EXISTS goodcar_vin_requests (
                request_id VARCHAR(100) PRIMARY KEY, vin VARCHAR(17) NOT NULL,
                status VARCHAR(16) NOT NULL, response {response_type}, created_at VARCHAR(40) NOT NULL
            )""")

    def claim(self, request_id: str, vin: str) -> tuple[bool, str | None]:
        with self.db.transaction(write=True) as q:
            inserted = q.execute(
                self.db.ignore_insert + " INTO goodcar_vin_requests(request_id, vin, status, created_at) "
                "VALUES (?, ?, 'pending', ?)", (request_id, vin, datetime.now(timezone.utc).isoformat()),
            ).rowcount == 1
            row = q.execute("SELECT vin, status, response FROM goodcar_vin_requests WHERE request_id=?" + self.db.for_update,
                            (request_id,)).fetchone()
            if not row or row["vin"] != vin:
                raise VinCheckError("The VIN request could not be verified. Please contact /admin.")
            if inserted:
                return True, None
            if row["status"] in {"report", "no_report", "completed"} and row["response"] is not None:
                # Older records used 'completed' for both reports and errors.
                has_report = row["status"] == "report" or (row["status"] == "completed" and
                    row["response"].startswith(f"VIN history report: {vin}\nSource: GoodCar"))
                return False, VinCheckResult(row["response"], has_report=has_report)
            return False, VinCheckResult(UNCERTAIN, has_report=False)

    def finish(self, request_id: str, response: str) -> None:
        with self.db.transaction(write=True) as q:
            status = "report" if getattr(response, "has_report", False) else "no_report"
            q.execute("UPDATE goodcar_vin_requests SET status=?, response=? WHERE request_id=? AND status='pending'",
                      (status, str(response), request_id))


def _label(key: object) -> str:
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", str(key))
    return name.replace("_", " ").replace("-", " ").strip().capitalize()


def _format_value(value: Any, lines: list[str], depth: int = 0) -> None:
    """Render nested records without assuming undocumented GoodCar field names."""
    indent = "  " * min(depth, 6)
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower().replace("_", "") in {"authorization", "apikey", "accesstoken", "password"}:
                continue
            if item is None or item == "":
                continue
            label = _label(key)
            if isinstance(item, (dict, list)):
                if not item:
                    lines.append(f"{indent}{label}: No entries returned")
                else:
                    lines.append(f"{indent}{label}:")
                    _format_value(item, lines, depth + 1)
            else:
                display = ("Yes" if item else "No") if isinstance(item, bool) else str(item)
                lines.append(f"{indent}{label}: {display}")
    elif isinstance(value, list):
        for number, item in enumerate(value, 1):
            if isinstance(item, (dict, list)):
                lines.append(f"{indent}{number}.")
                _format_value(item, lines, depth + 1)
            elif item is not None:
                lines.append(f"{indent}{number}. {item}")


def render_goodcar_response(vin: str, body: object) -> VinCheckResult:
    if not isinstance(body, dict):
        return VinCheckResult(UNAVAILABLE, has_report=False)
    errors = body.get("errors")
    if errors:
        if isinstance(errors, dict) and errors.get("vin"):
            return VinCheckResult("GoodCar could not validate that VIN. Please check it with the seller.", has_report=False)
        return VinCheckResult(UNAVAILABLE, has_report=False)
    status = body.get("status")
    if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
        return VinCheckResult(UNAVAILABLE, has_report=False)
    content = body.get("content")
    report_id = None
    if isinstance(content, dict) and "success" in content and "content" in content:
        # GoodCar's supplied schema permits a null content even with a report ID.
        # Without documented status semantics, do not claim a report exists or is clean.
        report_id = content.get("reportId")
        if content["success"] in (False, 0, "0", "false", "False"):
            content = None
        else:
            content = content.get("content")
    if not isinstance(content, (dict, list)) or not content:
        result = NO_DETAILS
        if isinstance(report_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", report_id):
            result += f" Provider reference: {report_id}. Contact /admin for help."
        return VinCheckResult(result, has_report=False)
    if isinstance(content, dict):
        returned_vin = content.get("vin") or content.get("VIN")
        if isinstance(returned_vin, str) and returned_vin.strip() and normalize_vin(returned_vin) != vin:
            return VinCheckResult("GoodCar returned a report for a different VIN. Please contact /admin.", has_report=False)
        if any(isinstance(key, str) and key.startswith("section_") for key in content):
            if not matches_vin(vin, content):
                return VinCheckResult("GoodCar returned a report for a different VIN. Please contact /admin.", has_report=False)
            if not has_report_content(content):
                return VinCheckResult(NO_DETAILS, has_report=False)
            return VinCheckResult(render_comprehensive_report(vin, content), has_report=True)
    lines = [f"VIN history report: {vin}", "Source: GoodCar (U.S. vehicle history records)", ""]
    _format_value(content, lines)
    if len(lines) == 3:
        return VinCheckResult(NO_DETAILS, has_report=False)
    lines.append("\nRecords depend on the data available. Missing records do not prove a clean history; "
                 "verify the VIN and arrange an independent inspection.")
    return VinCheckResult("\n".join(lines), has_report=True)


class GoodCarClient:
    def __init__(self, database: Database, api_key: str, *, client: httpx2.AsyncClient | None = None):
        self.requests = GoodCarRequests(database)
        self._api_key = api_key
        self._client = client or httpx2.AsyncClient(timeout=httpx2.Timeout(45.0, connect=10.0))
        self._owns_client = client is None

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _post(self, vin: str) -> httpx2.Response:
        url = "https://goodcar.com/business/api/vin-report-comprehensive"
        for attempt in range(4):
            response = await self._client.post(
                url, headers={"Authorization": "Bearer " + self._api_key}, data={"vin": vin},
                follow_redirects=False,
            )
            log.debug("GoodCar response received", extra={"details": {"status": response.status_code, "attempt": attempt + 1}})
            if response.status_code not in {301, 302, 303, 307, 308}:
                return response
            target = urljoin(url, response.headers.get("location", ""))
            try:
                parts = urlsplit(target)
                if (not response.headers.get("location") or parts.scheme != "https"
                        or parts.hostname not in {"goodcar.com", "www.goodcar.com", "business.goodcar.com"}
                        or parts.username or parts.password or parts.port not in (None, 443)):
                    raise VinCheckError("GoodCar returned an unsafe redirect. Please contact /admin.")
            except ValueError:
                raise VinCheckError("GoodCar returned an unsafe redirect. Please contact /admin.") from None
            url = target
        raise VinCheckError("GoodCar returned too many redirects. Please contact /admin.")

    async def check(self, vin: str, *, request_id: str) -> str:
        vin = normalize_vin(vin)
        if not vin:
            raise VinCheckError("Please provide a 17-character VIN using /vin VIN. VINs cannot contain I, O or Q.")
        log.info("VIN history check started", extra={"details": {"provider": "GoodCar", "vin": vin}})
        claimed, existing = self.requests.claim(request_id, vin)
        if not claimed:
            log.debug("Existing VIN request reused", extra={"details": {"has_report": bool(getattr(existing, "has_report", False))}})
            return existing or VinCheckResult(UNCERTAIN, has_report=False)
        try:
            response = await self._post(vin)
            # The documented error response can have JSON details on HTTP 4xx.
            try:
                body = response.json()
            except ValueError:
                body = None
            if response.status_code >= 500:
                result = VinCheckResult(UNCERTAIN, has_report=False)
            elif response.status_code >= 400:
                errors = body.get("errors") if isinstance(body, dict) else None
                result = VinCheckResult(("GoodCar could not validate that VIN. Please check it with the seller."
                          if isinstance(errors, dict) and errors.get("vin") else UNAVAILABLE), has_report=False)
            else:
                result = render_goodcar_response(vin, body)
        except (httpx2.HTTPError, VinCheckError) as exc:
            # Do not automatically repeat an ambiguous, potentially billable request.
            log.warning("GoodCar request did not complete", extra={"details": {"error_type": type(exc).__name__}})
            result = VinCheckResult(UNCERTAIN, has_report=False)
        self.requests.finish(request_id, result)
        log.info("VIN history check completed", extra={"details": {"provider": "GoodCar", "has_report": bool(result.has_report)}})
        return result

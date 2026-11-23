"""A narrow asynchronous adapter for the Telegram Bot API."""

from __future__ import annotations

import httpx2
import logging
import time

from car_finder.app_logging import TRACE

log = logging.getLogger(__name__)


class TelegramError(Exception):
    def __init__(self, method: str, code: int | None = None, retry_after: int | None = None):
        super().__init__(f"Telegram {method} failed" + (f" ({code})" if code else ""))
        self.code = code
        self.retry_after = retry_after


class TelegramClient:
    def __init__(self, token: str, client: httpx2.AsyncClient | None = None):
        self._base = f"https://api.telegram.org/bot{token}/"
        self._client = client or httpx2.AsyncClient(
            timeout=httpx2.Timeout(40.0, connect=10.0),
        )
        self._owns_client = client is None

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _call(self, method: str, data: dict) -> object:
        started = time.monotonic()
        try:
            response = await self._client.post(self._base + method, json=data)
            body = response.json()
        except (httpx2.HTTPError, ValueError) as exc:
            # Do not expose an exception containing a request URL with the bot token.
            log.warning("Telegram API request failed", extra={"details": {"method": method, "error_type": type(exc).__name__}})
            raise TelegramError(method) from None
        if not isinstance(body, dict) or not body.get("ok"):
            body = body if isinstance(body, dict) else {}
            parameters = body.get("parameters") or {}
            log.warning("Telegram API rejected request", extra={"details": {"method": method,
                "status": response.status_code, "error_code": body.get("error_code")}})
            raise TelegramError(method, body.get("error_code") or response.status_code, parameters.get("retry_after"))
        log.log(TRACE, "Telegram API request completed", extra={"details": {"method": method,
            "status": response.status_code, "duration_ms": round((time.monotonic() - started) * 1000)}})
        return body.get("result")

    async def get_updates(self, offset: int) -> list[dict]:
        result = await self._call("getUpdates", {
            "offset": offset, "timeout": 25, "allowed_updates": ["message", "pre_checkout_query"],
        })
        if not isinstance(result, list):
            raise TelegramError("getUpdates")
        return result

    async def send_message(self, chat_id: int, text: str) -> None:
        await self._call("sendMessage", {
            "chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True},
        })

    async def typing(self, chat_id: int) -> None:
        await self._call("sendChatAction", {"chat_id": chat_id, "action": "typing"})

    async def send_photo(self, chat_id: int, url: str, caption: str) -> None:
        captions = split_message(caption, limit=1024)
        await self._call("sendPhoto", {
            "chat_id": chat_id, "photo": url, "caption": captions[0] if captions else "",
        })

    async def send_invoice(self, chat_id: int, invoice: dict) -> None:
        await self._call("sendInvoice", {
            "chat_id": chat_id, "title": invoice["title"], "description": invoice["description"],
            "payload": invoice["payload"], "currency": "XTR",
            "prices": [{"label": invoice["title"], "amount": invoice["amount"]}],
            "start_parameter": "plans",
        })

    async def answer_pre_checkout(self, query_id: str, *, ok: bool, error: str = "") -> None:
        data = {"pre_checkout_query_id": query_id, "ok": ok}
        if not ok:
            data["error_message"] = error or "This invoice cannot be paid. Please request a new one with /stars."
        await self._call("answerPreCheckoutQuery", data)


def split_message(text: str, limit: int = 4000) -> list[str]:
    """Keep Telegram messages under its limit, including UTF-16 emoji widths."""
    if limit < 2:
        raise ValueError("Message limit must be at least two UTF-16 units")
    remaining = text.strip()
    parts: list[str] = []
    while remaining:
        width = 0
        end = 0
        for index, char in enumerate(remaining):
            units = 2 if ord(char) > 0xFFFF else 1
            if width + units > limit:
                break
            width += units
            end = index + 1
        if end == len(remaining):
            parts.append(remaining)
            break
        boundary = remaining.rfind("\n", 0, end)
        if boundary >= end // 2:
            end = boundary + 1
        parts.append(remaining[:end].strip())
        remaining = remaining[end:].strip()
    return [part for part in parts if part]

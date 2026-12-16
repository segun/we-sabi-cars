"""Display GoodCar's public report under the website's own URL."""

from __future__ import annotations

import re
from urllib.parse import quote, unquote, urljoin, urlsplit

import httpx2


REPORT_ID = re.compile(r"[A-Za-z0-9_-]{1,160}\Z")
_GOODCAR_HOSTS = {"goodcar.com", "www.goodcar.com"}
_PREFIX = "/vin-report-content"
_MAX_RESPONSE = 20 * 1024 * 1024
_ORIGIN = re.compile(r"(?i)(?:https?:)?//(?:www\.)?goodcar\.com(?=/|[\"'\s?#]|$)")


def share_report_id(value: object) -> str | None:
    """Accept only a provider-issued public share URL, never an arbitrary URL."""
    if not isinstance(value, str) or any(c.isspace() for c in value):
        return None
    try:
        parts = urlsplit(value)
        if (parts.scheme != "https" or parts.hostname not in _GOODCAR_HOSTS
                or parts.username or parts.password or parts.port not in (None, 443)
                or parts.query or parts.fragment):
            return None
    except ValueError:
        return None
    prefix = "/share-report/"
    if not parts.path.startswith(prefix):
        return None
    token = parts.path[len(prefix):]
    return token if REPORT_ID.fullmatch(token) else None


def public_report_link(value: object, website_public_url: str) -> str | None:
    token = share_report_id(value)
    return website_public_url.rstrip("/") + "/vin-report/" + token if token else None


def rewrite_report_links(text: str, website_public_url: str) -> str:
    """Upgrade old chat responses without sending a provider link to the customer."""
    def replace(match):
        url = match.group(0)
        return public_report_link(url, website_public_url) or "[Report link unavailable; contact /admin]"
    return re.sub(r"(?i)https?://(?:www\.)?goodcar\.com/[^\s<>\"']+", replace, text)


def _relative_url(value: str) -> str:
    value = _ORIGIN.sub(_PREFIX, value)
    if value.startswith("/") and not value.startswith(("//", _PREFIX + "/")):
        return _PREFIX + value
    return value


def _rewrite_css(text: str) -> str:
    text = _ORIGIN.sub(_PREFIX, text)
    text = re.sub(r"(?i)(url\(\s*['\"]?)(/)(?!/|vin-report-content/)", r"\1" + _PREFIX + "/", text)
    return re.sub(r"(?i)(@import\s+['\"])(/)(?!/|vin-report-content/)", r"\1" + _PREFIX + "/", text)


def _rewrite_js(text: str) -> str:
    text = _ORIGIN.sub(_PREFIX, text)
    # Common same-origin asset and GET API references need the proxy prefix.
    expression = (r"(?i)((?:\b(?:fetch|get|getJSON)\s*\(\s*|"
                  r"\bopen\s*\(\s*['\"]GET['\"]\s*,\s*|\b(?:url|src)\s*[:=]\s*)"
                  r"['\"])/(?!/|vin-report-content/)(?=[a-z0-9])")
    return re.sub(expression, r"\1" + _PREFIX + "/", text)


def _rewrite_html(text: str, upstream_path: str) -> str:
    # Resolve relative URLs against the original path through the proxy.
    text = re.sub(r"(?is)<base\b[^>]*>", "", text)
    text = re.sub(r"(?is)<meta\b[^>]*http-equiv\s*=\s*['\"]?content-security-policy[^>]*>", "", text)
    # Rewritten CSS and scripts no longer match the provider's integrity hashes.
    text = re.sub(r"(?i)\s+integrity\s*=\s*(['\"]).*?\1", "", text)
    text = _ORIGIN.sub(_PREFIX, text)

    def attribute(match):
        return match.group(1) + match.group(2) + _relative_url(match.group(3)) + match.group(2)

    text = re.sub(r"(?is)(\b(?:href|src|action|poster|data-src|data-url)\s*=\s*)(['\"])(.*?)\2",
                  attribute, text)
    def srcset(match):
        if re.search(r"(?:^|,)\s*data:", match.group(3), re.I):
            return match.group(0)
        sources = []
        for source in match.group(3).split(","):
            parts = source.strip().split(maxsplit=1)
            if parts:
                sources.append(_relative_url(parts[0]) + (" " + parts[1] if len(parts) > 1 else ""))
        return match.group(1) + match.group(2) + ", ".join(sources) + match.group(2)
    text = re.sub(r"(?is)(\bsrcset\s*=\s*)(['\"])(.*?)\2", srcset, text)
    text = _rewrite_css(text)
    text = re.sub(r"(?is)(<script\b[^>]*>)(.*?)(</script\s*>)",
                  lambda match: match.group(1) + _rewrite_js(match.group(2)) + match.group(3), text)
    base = '<base href="' + _PREFIX + quote(upstream_path, safe="/-._~") + '">'
    if re.search(r"(?i)<head\b[^>]*>", text):
        return re.sub(r"(?i)(<head\b[^>]*>)", lambda m: m.group(1) + base, text, count=1)
    return base + text


class ReportProxy:
    """Fetch only HTTPS resources from GoodCar, without forwarding user credentials."""

    def __init__(self, *, transport=None):
        self.transport = transport

    def get(self, raw_path: str, query: str = "") -> tuple[int, bytes, str]:
        try:
            path = unquote(raw_path, errors="strict")
        except UnicodeError:
            raise ValueError("Invalid report path") from None
        if (not path or path.startswith("/") or "\\" in path
                or any(ord(c) < 32 or ord(c) == 127 for c in path)
                or any(part in {".", ".."} for part in path.split("/"))
                or len(path) > 2048 or len(query) > 4096
                or any(ord(c) < 32 or ord(c) == 127 for c in query)):
            raise ValueError("Invalid report path")
        url = "https://goodcar.com/" + quote(path, safe="/-._~!$&'()*+,;=:@")
        if query:
            url += "?" + query

        with httpx2.Client(timeout=20, follow_redirects=False, transport=self.transport) as client:
            for _ in range(4):
                with client.stream("GET", url, headers={"User-Agent": "Mozilla/5.0", "Accept-Encoding": "identity"}) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        target = urljoin(url, response.headers.get("location", ""))
                        try:
                            parts = urlsplit(target)
                            if (not response.headers.get("location") or parts.scheme != "https"
                                    or parts.hostname not in _GOODCAR_HOSTS or parts.username or parts.password
                                    or parts.port not in (None, 443)):
                                raise ValueError("Unsafe report redirect")
                        except ValueError:
                            raise ValueError("Unsafe report redirect") from None
                        url = target
                        continue
                    if response.status_code != 200:
                        return (404 if response.status_code == 404 else 502, b"Report temporarily unavailable.", "text/plain; charset=utf-8")
                    chunks, size = [], 0
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > _MAX_RESPONSE:
                            raise ValueError("Report resource is too large")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    kind = response.headers.get("content-type", "application/octet-stream")
                    media = kind.split(";", 1)[0].strip().lower()
                    if media in {"text/html", "text/css", "application/javascript", "text/javascript"}:
                        encoding = response.encoding or "utf-8"
                        try:
                            text = body.decode(encoding)
                        except (LookupError, UnicodeDecodeError):
                            text = body.decode("utf-8", errors="replace")
                        if media == "text/html":
                            text = _rewrite_html(text, urlsplit(url).path)
                        elif media == "text/css":
                            text = _rewrite_css(text)
                        else:
                            text = _rewrite_js(text)
                        body, kind = text.encode("utf-8"), media + "; charset=utf-8"
                    return 200, body, kind
        raise ValueError("Too many report redirects")

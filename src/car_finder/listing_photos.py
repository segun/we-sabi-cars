"""Find photo links on the actual listing pages without sending images to a model."""
from __future__ import annotations

import asyncio
from html.parser import HTMLParser
import ipaddress
import json
import logging
import re
import socket
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx2

from car_finder.app_logging import TRACE, error_details
from car_finder.listing_history import listing_url_key

log = logging.getLogger(__name__)
MAX_PAGE_BYTES = 3 * 1024 * 1024
MAX_REDIRECTS = 3
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_NON_PHOTO = re.compile(r"(?:^|[/_.-])(?:logo|icon|placeholder|no[-_]?image|no[-_]?photo|blank|pixel|banner|avatar)(?:[/_.-]|$)", re.I)
_GALLERY = re.compile(r"(?:gallery|carousel|listing[-_ ]?(?:photo|image)|vehicle[-_ ]?(?:photo|image)|main[-_ ]?image)", re.I)
_OTHER_LISTINGS = re.compile(r"(?:recommend|related|similar|suggested|recently[-_ ]?viewed)", re.I)
_PRODUCT_TYPES = {"car", "vehicle", "product", "automobile"}


def _public_https_url(url: object) -> bool:
    """Reject URLs that cannot be safely fetched or used as an image link."""
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme.lower() != "https" or not host or parts.username or parts.password
                or parts.port not in (None, 443) or host.endswith((".localhost", ".local", ".internal"))
                or host == "localhost"):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return "." in host
    except ValueError:
        return False


def _photo_link(value: object, page_url: str) -> tuple[str | None, str]:
    if not isinstance(value, str) or not value.strip():
        return None, "empty_url"
    value = value.strip()
    if value.startswith(("data:", "blob:", "javascript:")):
        return None, "not_a_remote_image_url"
    try:
        url = urljoin(page_url, value)
    except ValueError:
        return None, "invalid_url"
    if not _public_https_url(url):
        return None, "unsafe_or_non_https_url"
    path = urlsplit(url).path.lower()
    if _NON_PHOTO.search(path) or path.endswith((".svg", ".ico", ".gif")):
        return None, "logo_placeholder_or_icon"
    return url, "accepted"


def _image_values(value: object):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _image_values(item)
    elif isinstance(value, dict):
        for key in ("contentUrl", "url"):
            if key in value:
                yield from _image_values(value[key])


def _node_url(value: object, page_url: str) -> tuple[str, str, str] | None:
    if isinstance(value, dict):
        value = value.get("@id") or value.get("url")
    if not isinstance(value, str) or not value or value.startswith("_:"):
        return None
    try:
        return listing_url_key(urljoin(page_url, value))
    except ValueError:
        return None


def _product_nodes(value: object):
    """Visit primary entities, not products nested under recommendations."""
    if isinstance(value, list):
        for item in value:
            yield from _product_nodes(item)
    elif isinstance(value, dict):
        raw_types = value.get("@type", [])
        raw_types = raw_types if isinstance(raw_types, list) else [raw_types]
        types = {re.split(r"[/#: ]", str(item).lower())[-1] for item in raw_types}
        if types & _PRODUCT_TYPES:
            yield value
        for key in ("@graph", "mainEntity"):
            if key in value:
                yield from _product_nodes(value[key])


class _ListingPageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.metadata: dict[str, list[str]] = {}
        self.canonical: list[str] = []
        self.json_scripts: list[str] = []
        self.gallery: list[str] = []
        self.image_tag_count = 0
        self._script: list[str] | None = None
        self._stack: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        values = {key.lower(): value or "" for key, value in attrs}
        if tag == "meta":
            name = (values.get("property") or values.get("name") or "").lower()
            if name in {"og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src", "og:url"}:
                self.metadata.setdefault(name, []).append(values.get("content", ""))
        elif tag == "link" and "canonical" in values.get("rel", "").lower().split():
            self.canonical.append(values.get("href", ""))
        elif tag == "script" and values.get("type", "").lower().split(";")[0].strip() == "application/ld+json":
            self._script = []
        elif tag == "img":
            self.image_tag_count += 1
            context = " ".join(marker for _, marker in self._stack) + " " + " ".join(
                values.get(key, "") for key in ("class", "id", "data-testid", "alt"))
            if _GALLERY.search(context) and not _OTHER_LISTINGS.search(context):
                for key in ("data-original", "data-src", "data-lazy-src", "src"):
                    if values.get(key):
                        self.gallery.append(values[key])
        if tag not in _VOID_TAGS:
            self._stack.append((tag, " ".join(values.get(key, "") for key in ("class", "id", "data-testid"))))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "script" and self._script is not None:
            self.json_scripts.append("".join(self._script))
            self._script = None
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index][0] == tag:
                del self._stack[index:]
                break

    def handle_data(self, data):
        if self._script is not None:
            self._script.append(data)


def image_from_listing_page(html: str, page_url: str) -> tuple[str | None, str]:
    """Find a link to the primary vehicle's image in this exact page's HTML."""
    parser = _ListingPageParser()
    parser.feed(html)
    expected = listing_url_key(page_url)
    for declared in parser.canonical + parser.metadata.get("og:url", []):
        actual = _node_url(declared, page_url)
        if actual and actual != expected:
            log.debug("Listing photo page identity mismatch", extra={"details": {
                "listing_url": page_url, "declared_url": declared, "reason": "different_listing_page"}})
            return None, "different_listing_page"

    matched, anonymous = [], []
    for script in parser.json_scripts:
        try:
            data = json.loads(script)
        except (ValueError, RecursionError):
            log.log(TRACE, "Listing photo structured data rejected", extra={"details": {
                "listing_url": page_url, "reason": "invalid_json_ld"}})
            continue
        for node in _product_nodes(data):
            identities = [key for name in ("url", "@id", "mainEntityOfPage")
                          if (key := _node_url(node.get(name), page_url))]
            if identities and any(identity != expected for identity in identities):
                log.log(TRACE, "Listing photo structured data rejected", extra={"details": {
                    "listing_url": page_url, "reason": "different_product"}})
                continue
            (matched if identities else anonymous).append(node)

    products = matched + (anonymous if len(anonymous) == 1 else [])
    candidates: list[tuple[str, str]] = []
    for product in products:
        candidates.extend((value, "json_ld") for value in _image_values(product.get("image")))
    for name in ("og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src"):
        candidates.extend((value, name) for value in parser.metadata.get(name, []))
    candidates.extend((value, "listing_gallery") for value in parser.gallery)
    log.log(TRACE, "Listing photo page parsed", extra={"details": {
        "listing_url": page_url, "structured_data_count": len(parser.json_scripts),
        "matching_product_count": len(matched), "anonymous_product_count": len(anonymous),
        "image_tag_count": parser.image_tag_count, "gallery_image_count": len(parser.gallery),
        "candidate_count": len(candidates)}})
    for raw, source in candidates:
        url, reason = _photo_link(raw, page_url)
        log.log(TRACE, "Listing photo candidate evaluated", extra={"details": {
            "listing_url": page_url, "image_url": raw, "source": source, "reason": reason}})
        if url:
            return url, source
    return None, "no_usable_image_link"


async def _resolve(host: str) -> list[str]:
    addresses = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(item[4][0] for item in addresses))


Resolver = Callable[[str], Awaitable[list[str]]]


class ListingPhotoExtractor:
    def __init__(self, *, resolver: Resolver = _resolve, transport: httpx2.AsyncBaseTransport | None = None):
        self.resolver = resolver
        self.transport = transport

    async def _page(self, client: httpx2.AsyncClient, original: str) -> tuple[str | None, str]:
        current = original
        for redirects in range(MAX_REDIRECTS + 1):
            if not _public_https_url(current):
                return None, "unsafe_listing_url"
            parts = urlsplit(current)
            host = (parts.hostname or "").encode("idna").decode("ascii")
            try:
                addresses = await asyncio.wait_for(self.resolver(host), timeout=4)
                if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
                    return None, "non_public_or_missing_dns_address"
            except (OSError, TimeoutError, ValueError):
                return None, "dns_resolution_failed"
            # Connect to the validated IP, while retaining the original Host and
            # TLS server name. This prevents a second DNS lookup changing the target.
            addresses = sorted(set(addresses), key=lambda ip: ipaddress.ip_address(ip).version)
            failure = "connection_failed"
            for address in addresses[:4]:
                authority = f"[{address}]" if ":" in address else address
                pinned = urlunsplit(("https", authority, parts.path or "/", parts.query, ""))
                try:
                    async with client.stream("GET", pinned, headers={"Host": host},
                                             extensions={"sni_hostname": host}) as response:
                        status = response.status_code
                        log.log(TRACE, "Listing photo page response", extra={"details": {
                            "listing_url": original, "page_url": current, "status": status,
                            "redirect_count": redirects, "content_type": response.headers.get("content-type", "")}})
                        if status in {301, 302, 303, 307, 308}:
                            target = urljoin(current, response.headers.get("location", ""))
                            if not _public_https_url(target) or listing_url_key(target) != listing_url_key(original):
                                return None, "redirect_to_different_or_unsafe_page"
                            if redirects == MAX_REDIRECTS:
                                return None, "too_many_redirects"
                            current = target
                            break
                        if status != 200:
                            return None, f"http_{status}"
                        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
                        if content_type and content_type not in {"text/html", "application/xhtml+xml"}:
                            return None, "not_an_html_page"
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            remaining = MAX_PAGE_BYTES - len(body)
                            body.extend(chunk[:remaining])
                            if len(chunk) > remaining or len(body) == MAX_PAGE_BYTES:
                                log.log(TRACE, "Listing photo page truncated", extra={"details": {
                                    "listing_url": original, "maximum_bytes": MAX_PAGE_BYTES}})
                                break
                        try:
                            return body.decode(response.encoding or "utf-8", errors="replace"), "page_fetched"
                        except LookupError:
                            return body.decode("utf-8", errors="replace"), "page_fetched"
                except httpx2.TimeoutException:
                    failure = "request_timeout"
                except httpx2.HTTPError as exc:
                    failure = "connection_failed"
                    log.log(TRACE, "Listing photo page connection failed", extra={"details": {
                        "listing_url": original, "error_type": type(exc).__name__}})
            else:
                return None, failure
        return None, "too_many_redirects"

    async def _one(self, client: httpx2.AsyncClient, title: str, url: str) -> dict[str, str] | None:
        log.debug("Listing photo lookup started", extra={"details": {"listing_url": url}})
        try:
            async with asyncio.timeout(15):
                html, reason = await self._page(client, url)
                image, source = image_from_listing_page(html, url) if html is not None else (None, reason)
        except TimeoutError:
            image, source = None, "lookup_timeout"
        except Exception as exc:
            image, source = None, "extraction_error"
            log.log(TRACE, "Listing photo extraction error", extra={"details": {
                "listing_url": url, **error_details(exc)}})
        log.debug("Listing photo lookup completed", extra={"details": {
            "listing_url": url, "outcome": "found" if image else "not_found", "reason": source,
            "image_url": image}})
        return {"url": image, "caption": title + "\n" + url} if image else None

    async def extract(self, listings: list[tuple[str, str]]) -> list[dict[str, str]]:
        async def fetch(title: str, url: str):
            # A separate connection pool per listing also keeps TLS sessions for
            # different hostnames separate if they share an IP address.
            try:
                async with httpx2.AsyncClient(transport=self.transport, trust_env=False, follow_redirects=False,
                                              timeout=httpx2.Timeout(8, connect=3), headers={
                                                  "User-Agent": "Mozilla/5.0 (compatible; WeSabiCars/1.0)",
                                                  "Accept": "text/html,application/xhtml+xml",
                                              }) as client:
                    return await self._one(client, title, url)
            except Exception as exc:
                log.debug("Listing photo lookup completed", extra={"details": {
                    "listing_url": url, "outcome": "not_found", "reason": "client_error",
                    "error_type": type(exc).__name__}})
                return None

        results = await asyncio.gather(*(fetch(title, url) for title, url in listings))
        photos = [result for result in results if result]
        log.debug("Listing photo extraction completed", extra={"details": {
            "listing_count": len(listings), "photo_count": len(photos)}})
        return photos

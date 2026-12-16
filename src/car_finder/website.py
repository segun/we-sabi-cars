"""Public WeSabiCars website and browser chat API."""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hashlib import sha256
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

import httpx2
from bachs import BachsWebhookError
from dotenv import load_dotenv

from car_finder.accounts import Accounts
from car_finder.app_logging import configure_logging, error_details
from car_finder.config import Settings
from car_finder.contact import ContactUnavailable, send_contact_feedback, validate_contact
from car_finder.database import Database
from car_finder.email_otp import EmailOTP
from car_finder.local_bachs import local_checkout, start_test_events, website_bachs_settings
from car_finder.login_attempts import LoginDenied
from car_finder.marketing import Marketing
from car_finder.plans import PLANS, VIN_PRICE_USD
from car_finder.payments import BachsSettings, Payments, PaymentsUnavailable
from car_finder.report_proxy import REPORT_ID, ReportProxy, rewrite_report_links
from car_finder.website_store import HandoffConflict, WebsiteStore, csrf_for


class WebsiteApplication:
    def __init__(self, database: Database, *, secure_cookie: bool = False, timezone_name: str = "Africa/Lagos",
                 otp: EmailOTP | None = None, contact_sender=None, report_proxy=None,
                 bachs: BachsSettings | None = None, vin_enabled: bool = True,
                 website_public_url: str = "https://nextline.chat"):
        self.accounts = Accounts(database, timezone_name)
        self.store = WebsiteStore(database)
        self.payments = Payments(self.accounts, bachs, website_public_url, vin_enabled=vin_enabled)
        self.marketing = Marketing(database, timezone_name)
        self.otp = otp or EmailOTP.from_env(database)
        self.contact_sender = contact_sender or send_contact_feedback
        self.report_proxy = report_proxy or ReportProxy()
        self.website_public_url = website_public_url
        self.secure_cookie = secure_cookie
        self.attempts: dict[str, deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def allow(self, address: str, action: str, limit: int) -> bool:
        current = time.monotonic()
        key = f"{action}:{address}"
        with self.lock:
            attempts = self.attempts[key]
            while attempts and attempts[0] < current - 60:
                attempts.popleft()
            if len(attempts) >= limit:
                return False
            attempts.append(current)
        return True


class WebsiteServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, application: WebsiteApplication):
        self.application = application
        super().__init__(address, WebsiteHandler)


class WebsiteHandler(BaseHTTPRequestHandler):
    server: WebsiteServer
    server_version = "WeSabiCars"
    sys_version = ""

    def log_message(self, format, *args):
        # Avoid logging customer messages, cookies and query strings.
        pass

    def _reply(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8", *, cookie: str = "",
               report_content: bool = False, retry_after: int | None = None):
        path = urlsplit(self.path).path
        route = path if path in {"/api/plans", "/api/session", "/api/auth/start", "/api/auth/verify", "/api/auth/handoff", "/api/profile/name", "/api/logout", "/api/messages", "/api/contact", "/api/marketing/visit", "/api/marketing/link"} else "static or other"
        logging.getLogger(__name__).debug("Website request completed", extra={"details": {"method": self.command, "route": route, "status": int(status)}})
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN" if report_content else "DENY")
        self.send_header("Referrer-Policy", "no-referrer" if path.startswith(("/vin-report/", "/vin-report-content/"))
                         else "strict-origin-when-cross-origin")
        if report_content:
            # The provider's scripts run in an opaque sandbox, never in the chat's origin.
            self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-modals allow-downloads; "
                             "default-src 'self' https: data: blob: 'unsafe-inline' 'unsafe-eval'; "
                             "frame-ancestors 'self'")
            self.send_header("Access-Control-Allow-Origin", "*")
        else:
            checkout_policy = "script-src 'self'; "
            if path == "/chat" and local_checkout(self.server.application.payments):
                # The sandbox overlay creates a style element and a cross-origin checkout frame.
                checkout_policy = ("script-src 'self' https://checkout.bachs.io/bachs.js; "
                                   "frame-src https://sandbox-checkout.bachs.io; "
                                   "style-src-elem 'self' 'unsafe-inline'; ")
            self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' https: data:; "
                             "style-src 'self'; " + checkout_policy + "connect-src 'self'; "
                             "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if retry_after is not None:
            self.send_header("Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: dict, *, cookie: str = "", retry_after: int | None = None):
        self._reply(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), cookie=cookie, retry_after=retry_after)

    def _token(self) -> str:
        try:
            cookie = SimpleCookie()
            cookie.load(self.headers.get("Cookie", ""))
            return cookie["wesabicars_chat"].value if "wesabicars_chat" in cookie else ""
        except Exception:
            return ""

    def _client_address(self) -> str:
        peer = self.client_address[0]
        try:
            # The local Nginx proxy replaces X-Real-IP; never trust it from a remote peer.
            if ipaddress.ip_address(peer).is_loopback:
                forwarded = self.headers.get("X-Real-IP", "").strip()
                if forwarded:
                    return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
        return peer

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16_000 or self.headers.get_content_type() != "application/json":
                raise ValueError
            result = json.loads(self.rfile.read(length))
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, UnicodeError):
            raise ValueError("Invalid request.") from None

    def do_GET(self):
        try:
            path = urlsplit(self.path).path
            static = {
                "/": ("index.html", "text/html; charset=utf-8"),
                "/chat": ("chat.html", "text/html; charset=utf-8"),
                "/contact": ("contact.html", "text/html; charset=utf-8"),
                "/assets/site.css": ("site.css", "text/css; charset=utf-8"),
                "/assets/home.js": ("home.js", "text/javascript; charset=utf-8"),
                "/assets/marketing.js": ("marketing.js", "text/javascript; charset=utf-8"),
                "/assets/chat.js": ("chat.js", "text/javascript; charset=utf-8"),
                "/assets/contact.js": ("contact.js", "text/javascript; charset=utf-8"),
                "/assets/vin-report.js": ("vin-report.js", "text/javascript; charset=utf-8"),
                "/assets/vin-report.css": ("vin-report.css", "text/css; charset=utf-8"),
                "/assets/brand.png": ("brand.png", "image/png"),
                "/assets/favicon.svg": ("favicon.svg", "image/svg+xml"),
            }
            if path.startswith("/vin-report/") and REPORT_ID.fullmatch(path[len("/vin-report/"):]):
                return self._reply(HTTPStatus.OK, (Path(__file__).parent / "site" / "vin-report.html").read_bytes(),
                                   "text/html; charset=utf-8")
            if path.startswith("/vin-report-content/"):
                # A single provider report can contain hundreds of assets.
                if not self.server.application.allow(self._client_address(), "vin-report", 1000):
                    return self._reply(HTTPStatus.TOO_MANY_REQUESTS, b"Please try again later.", "text/plain; charset=utf-8", report_content=True)
                try:
                    code, body, kind = self.server.application.report_proxy.get(
                        path[len("/vin-report-content/"):], urlsplit(self.path).query)
                except (ValueError, OSError, httpx2.HTTPError):
                    return self._reply(HTTPStatus.BAD_GATEWAY, b"Report temporarily unavailable.", "text/plain; charset=utf-8", report_content=True)
                return self._reply(code, body, kind, report_content=True)
            if path in static:
                filename, kind = static[path]
                return self._reply(HTTPStatus.OK, (Path(__file__).parent / "site" / filename).read_bytes(), kind)
            if path == "/api/plans":
                payments = self.server.application.payments
                return self._json(HTTPStatus.OK, {"plans": [
                    {"code": plan.code, "name": plan.name, "price_usd": str(plan.price_usd),
                     "daily_results": plan.daily_results, "listings_per_result": plan.listings_per_result,
                     "scheduled_searches": plan.scheduled_searches}
                    for plan in PLANS.values()
                ], "vin_price_usd": str(VIN_PRICE_USD), "vin_enabled": payments.vin_enabled,
                    "checkout": payments.settings.environment if payments.settings else None})
            token = self._token()
            session = self.server.application.store.session(token)
            if session and not self.server.application.accounts.email_verified(session["user_id"], session["email"]):
                session = None
            if path == "/api/session":
                account = self.server.application.accounts.get(session["user_id"]) if session else None
                return self._json(HTTPStatus.OK, {"authenticated": bool(session), "name": session["full_name"] if session else None,
                    "email": session["email"] if session else None, "csrf": csrf_for(token) if session else None,
                    "name_required": bool(session and not session["full_name"]),
                    "linked": bool(session and self.server.application.accounts.linked_account(session["user_id"])),
                    "plan": account.plan.name if account else None})
            if not session:
                return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please register to start chatting."})
            if path == "/api/orders":
                app = self.server.application
                user_id = session["user_id"]
                return self._json(HTTPStatus.OK, {"orders": app.payments.history(user_id),
                    "plan": app.accounts.get(user_id).plan.name, "vin_credits": app.accounts.vin_credits(user_id)})
            if path.startswith("/api/orders/"):
                try:
                    order = self.server.application.payments.status(session["user_id"], path.removeprefix("/api/orders/"))
                except ValueError:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "Order not found for this account."})
                except PaymentsUnavailable:
                    return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Confirmation is temporarily unavailable."})
                return self._json(HTTPStatus.OK, order)
            if path == "/api/messages":
                messages, pending = self.server.application.store.messages(session["user_id"])
                for message in messages:
                    if message["role"] == "assistant" and "vin history report:" in message["text"].lower():
                        message["text"] = rewrite_report_links(message["text"], self.server.application.website_public_url)
                return self._json(HTTPStatus.OK, {"messages": messages, "pending": pending})
            return self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            logging.getLogger(__name__).error("Website request failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not load the chat. Please try again."})

    def do_POST(self):
        try:
            path, app = urlsplit(self.path).path, self.server.application
            address = self.client_address[0]
            if path == "/api/bachs/webhook":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if not 0 < length <= 512_000:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid payload."})
                try:
                    app.payments.webhook(self.rfile.read(length), self.headers)
                except BachsWebhookError:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "Invalid webhook."})
                except Exception as exc:
                    logging.getLogger(__name__).warning("Bachs notification failed (%s)", type(exc).__name__)
                    return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Retry later."})
                return self._json(HTTPStatus.OK, {"ok": True})
            if path == "/api/marketing/visit":
                if not app.allow(self._client_address(), "marketing-visit", 30):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment."})
                body = self._body()
                session = app.store.session(self._token())
                if session and not app.accounts.email_verified(session["user_id"], session["email"]):
                    session = None
                app.marketing.visit(body, client_ip=self._client_address(),
                                    user_agent=self.headers.get("User-Agent", ""),
                                    user_id=session["user_id"] if session else None)
                return self._json(HTTPStatus.ACCEPTED, {"ok": True})
            if path == "/api/marketing/link":
                token = self._token()
                session = app.store.session(token)
                if not session or not app.accounts.email_verified(session["user_id"], session["email"]):
                    return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please sign in."})
                if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf_for(token)):
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "Your session has expired. Reload and try again."})
                body = self._body()
                return self._json(HTTPStatus.OK, {"linked": app.marketing.link(session["user_id"], body.get("visit"))})
            if path == "/api/contact":
                body = self._body()
                email, message, source = validate_contact(body.get("email"), body.get("message"), body.get("source"))
                address = self._client_address()
                email_key = sha256(email.casefold().encode("utf-8")).hexdigest()
                if (not app.allow("all", "contact-total", 120) or not app.allow(address, "contact", 5)
                        or not app.allow(email_key, "contact-email", 3)):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment before sending another message."})
                app.contact_sender(email, message, source)
                return self._json(HTTPStatus.ACCEPTED, {"ok": True})
            if path in {"/api/register", "/api/login"}:
                return self._json(HTTPStatus.GONE, {"error": "Sign in with an email verification code."})
            if path == "/api/auth/handoff":
                if not app.allow(address, "handoff", 15):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment before trying again."})
                body = self._body()
                current = app.store.session(self._token())
                if current and not app.accounts.email_verified(current["user_id"], current["email"]):
                    current = None
                proof = app.store.consume_payment_handoff(body.get("token"),
                    current_user_id=current["user_id"] if current else None)
                token, user_id = app.store.sign_in_verified(proof["email"])
                try:
                    app.marketing.link(user_id, body.get("visit"))
                    note = app.accounts.mark_verified_email(user_id, proof["email"], channel="website",
                                                            expected_telegram_user_id=proof["telegram_user_id"])
                    if app.accounts.linked_account(user_id) != proof["telegram_user_id"]:
                        raise ValueError(note or "Could not link your accounts. Please contact support.")
                except Exception:
                    app.store.logout(token)
                    raise
                secure = "; Secure" if app.secure_cookie else ""
                cookie = f"wesabicars_chat={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=7776000{secure}"
                account = app.accounts.get(user_id)
                name = app.store.session(token)["full_name"]
                return self._json(HTTPStatus.OK, {"csrf": csrf_for(token), "open_plans": True,
                    "name_required": not bool(name), "linked": True,
                    "plan": account.plan.name if account else None}, cookie=cookie)
            if path == "/api/auth/start":
                if not app.allow(address, "account", 10):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment before trying again."})
                current = app.store.session(self._token())
                if current and app.accounts.email_verified(current["user_id"], current["email"]):
                    return self._json(HTTPStatus.CONFLICT, {"error": "A chat is already open in this browser."})
                body = self._body()
                if not isinstance(body.get("email"), str):
                    raise ValueError("Please enter your email address.")
                challenge, warning = app.otp.issue_with_warning("website", body["email"])
                return self._json(HTTPStatus.OK, {"challenge": challenge, "warning": warning})
            if path == "/api/auth/verify":
                if not app.allow(address, "verify", 15):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment before trying again."})
                body = self._body()
                proof = app.otp.verify(body.get("challenge"), body.get("code"), purpose="website")
                token, user_id = app.store.sign_in_verified(proof["email_key"], proof["display_name"] or "")
                try:
                    app.marketing.link(user_id, body.get("visit"))
                    note = app.accounts.mark_verified_email(user_id, proof["email_key"], channel="website")
                except ValueError:
                    app.store.logout(token)
                    raise
                secure = "; Secure" if app.secure_cookie else ""
                cookie = f"wesabicars_chat={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=7776000{secure}"
                account = app.accounts.get(user_id)
                name = app.store.session(token)["full_name"]
                return self._json(HTTPStatus.OK, {"csrf": csrf_for(token), "notice": note,
                    "name_required": not bool(name),
                    "linked": app.accounts.linked_account(user_id) is not None,
                    "plan": account.plan.name if account else None}, cookie=cookie)
            if path == "/api/profile/name":
                token = self._token()
                session = app.store.session(token)
                if not session or not app.accounts.email_verified(session["user_id"], session["email"]):
                    return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please sign in."})
                if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf_for(token)):
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "Your session has expired. Reload and try again."})
                name = app.store.complete_name(session["user_id"], self._body().get("name"))
                return self._json(HTTPStatus.OK, {"name": name})
            if path == "/api/logout":
                token = self._token()
                if not app.store.session(token):
                    return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please sign in."})
                if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf_for(token)):
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "Your session has expired. Reload and try again."})
                app.store.logout(token)
                secure = "; Secure" if app.secure_cookie else ""
                return self._json(HTTPStatus.OK, {"ok": True}, cookie=f"wesabicars_chat=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0{secure}")
            if path in {"/api/messages", "/api/checkout", "/api/checkout/quote"}:
                token = self._token()
                session = app.store.session(token)
                if not session or not app.accounts.email_verified(session["user_id"], session["email"]):
                    return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please register to start chatting."})
                if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf_for(token)):
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "Your session has expired. Reload and try again."})
                if path != "/api/messages":
                    user_id = session["user_id"]
                    if app.accounts.is_blocked(user_id):
                        return self._json(HTTPStatus.FORBIDDEN, {"error": "Please contact support."})
                    if not app.allow(str(user_id), "checkout", 20):
                        return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment."})
                    body = self._body()
                    try:
                        if path == "/api/checkout/quote":
                            order = app.payments.quote(user_id, body.get("code"))
                        else:
                            order = app.payments.checkout(user_id, body.get("reference"))
                    except PaymentsUnavailable:
                        return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Could not open checkout. Check the order status or contact support."})
                    return self._json(HTTPStatus.OK, order)
                if not app.allow(address, "message", 60):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment before sending another message."})
                body = self._body()
                if not isinstance(body.get("text"), str):
                    raise ValueError("Enter a message.")
                created = app.store.enqueue(session["user_id"], body["text"], body.get("message_id"))
                return self._json(HTTPStatus.ACCEPTED, {"queued": created})
            return self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
        except LoginDenied as exc:
            return self._json(exc.status, {"error": str(exc)}, retry_after=exc.retry_after)
        except HandoffConflict as exc:
            return self._json(HTTPStatus.CONFLICT, {"error": str(exc)})
        except ContactUnavailable as exc:
            logging.getLogger(__name__).warning("Contact email could not be sent")
            return self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)})
        except ValueError as exc:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            logging.getLogger(__name__).error("Website request failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
            return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not complete the request. Please try again."})


def main() -> int:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # Report URLs contain bearer tokens; HTTP client request logs include URLs.
    for name in ("httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    log_handler = None
    try:
        settings = Settings.from_env()
        database = Database(settings.database_url or settings.database_path, mysql_ssl_ca=settings.mysql_ssl_ca)
        log_handler = configure_logging(database, "website")
        bachs, local_events = website_bachs_settings(os.environ)
        application = WebsiteApplication(database, timezone_name=settings.timezone, website_public_url=settings.website_public_url,
            bachs=bachs, vin_enabled=bool(settings.goodcar_api_key or settings.vinaudit_api_key),
            secure_cookie=os.environ.get("WEBSITE_COOKIE_SECURE", "").lower() in {"1", "true", "yes"})
        server = WebsiteServer((os.environ.get("WEBSITE_HOST", "127.0.0.1"), int(os.environ.get("WEBSITE_PORT", "8000"))), application)
    except (ValueError, OSError) as exc:
        logging.error("Website configuration failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
        if log_handler:
            logging.getLogger().removeHandler(log_handler)
            log_handler.close()
        return 2
    stop_events = start_test_events(application.payments) if local_events else None
    try:
        logging.info("Website listening on %s:%s", *server.server_address[:2])
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        if stop_events:
            stop_events.set()
        server.server_close()
        logging.getLogger().removeHandler(log_handler)
        log_handler.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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
import uuid
from urllib.parse import urlsplit

from dotenv import load_dotenv

from car_finder.accounts import Accounts
from car_finder.app_logging import configure_logging, error_details
from car_finder.config import Settings
from car_finder.contact import ContactUnavailable, send_contact_feedback, validate_contact
from car_finder.database import Database
from car_finder.email_otp import EmailOTP
from car_finder.marketing import Marketing
from car_finder.plans import PLANS
from car_finder.website_store import HandoffConflict, WebsiteStore, csrf_for


class WebsiteApplication:
    def __init__(self, database: Database, *, secure_cookie: bool = False, timezone_name: str = "Africa/Lagos",
                 otp: EmailOTP | None = None, contact_sender=None):
        self.accounts = Accounts(database, timezone_name)
        self.store = WebsiteStore(database)
        self.marketing = Marketing(database, timezone_name)
        self.otp = otp or EmailOTP.from_env(database)
        self.contact_sender = contact_sender or send_contact_feedback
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

    def _reply(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8", *, cookie: str = ""):
        path = urlsplit(self.path).path
        route = path if path in {"/api/plans", "/api/session", "/api/auth/start", "/api/auth/verify", "/api/auth/handoff", "/api/logout", "/api/messages", "/api/contact", "/api/marketing/visit", "/api/marketing/link"} else "static or other"
        logging.getLogger(__name__).debug("Website request completed", extra={"details": {"method": self.command, "route": route, "status": int(status)}})
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' https: data:; "
                         "style-src 'self'; script-src 'self'; connect-src 'self'; "
                         "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: dict, *, cookie: str = ""):
        self._reply(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), cookie=cookie)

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
                "/assets/brand.png": ("brand.png", "image/png"),
                "/assets/favicon.svg": ("favicon.svg", "image/svg+xml"),
            }
            if path in static:
                filename, kind = static[path]
                return self._reply(HTTPStatus.OK, (Path(__file__).parent / "site" / filename).read_bytes(), kind)
            if path == "/api/plans":
                return self._json(HTTPStatus.OK, {"plans": [
                    {"code": plan.code, "name": plan.name, "price_ngn": plan.price_ngn,
                     "daily_results": plan.daily_results, "vin_checks_per_payment": plan.vin_checks_per_payment,
                     "scheduled_searches": plan.scheduled_searches, "listing_photos": plan.listing_photos}
                    for plan in PLANS.values()
                ]})
            token = self._token()
            session = self.server.application.store.session(token)
            if session and not self.server.application.accounts.email_verified(session["user_id"], session["email"]):
                session = None
            if path == "/api/session":
                account = self.server.application.accounts.get(session["user_id"]) if session else None
                return self._json(HTTPStatus.OK, {"authenticated": bool(session), "name": session["full_name"] if session else None,
                    "email": session["email"] if session else None, "csrf": csrf_for(token) if session else None,
                    "linked": bool(session and self.server.application.accounts.linked_account(session["user_id"])),
                    "plan": account.plan.name if account else None})
            if not session:
                return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please register to start chatting."})
            if path == "/api/messages":
                messages, pending = self.server.application.store.messages(session["user_id"])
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
                notice = None
                try:
                    app.store.enqueue(user_id, "/pay", str(uuid.uuid4()))
                except Exception as exc:
                    logging.getLogger(__name__).warning("Could not open payment options (%s)", type(exc).__name__)
                    notice = "Signed in, but payment options could not be opened automatically. Send /pay in this chat."
                secure = "; Secure" if app.secure_cookie else ""
                cookie = f"wesabicars_chat={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age=7776000{secure}"
                account = app.accounts.get(user_id)
                return self._json(HTTPStatus.OK, {"csrf": csrf_for(token), "notice": notice,
                    "linked": True, "plan": account.plan.name if account else None}, cookie=cookie)
            if path == "/api/auth/start":
                if not app.allow(address, "account", 10):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment before trying again."})
                current = app.store.session(self._token())
                if current and app.accounts.email_verified(current["user_id"], current["email"]):
                    return self._json(HTTPStatus.CONFLICT, {"error": "A chat is already open in this browser."})
                body = self._body()
                if not isinstance(body.get("email"), str) or not isinstance(body.get("name", ""), str):
                    raise ValueError("Please enter your email address.")
                challenge = app.otp.issue("website", body["email"], name=body.get("name", ""))
                return self._json(HTTPStatus.OK, {"challenge": challenge})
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
                return self._json(HTTPStatus.OK, {"csrf": csrf_for(token), "notice": note,
                    "linked": app.accounts.linked_account(user_id) is not None,
                    "plan": account.plan.name if account else None}, cookie=cookie)
            if path == "/api/logout":
                token = self._token()
                if not app.store.session(token):
                    return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please sign in."})
                if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf_for(token)):
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "Your session has expired. Reload and try again."})
                app.store.logout(token)
                secure = "; Secure" if app.secure_cookie else ""
                return self._json(HTTPStatus.OK, {"ok": True}, cookie=f"wesabicars_chat=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0{secure}")
            if path == "/api/messages":
                token = self._token()
                session = app.store.session(token)
                if not session or not app.accounts.email_verified(session["user_id"], session["email"]):
                    return self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please register to start chatting."})
                if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf_for(token)):
                    return self._json(HTTPStatus.FORBIDDEN, {"error": "Your session has expired. Reload and try again."})
                if not app.allow(address, "message", 60):
                    return self._json(HTTPStatus.TOO_MANY_REQUESTS, {"error": "Please wait a moment before sending another message."})
                body = self._body()
                if not isinstance(body.get("text"), str):
                    raise ValueError("Enter a message.")
                created = app.store.enqueue(session["user_id"], body["text"], body.get("message_id"))
                return self._json(HTTPStatus.ACCEPTED, {"queued": created})
            return self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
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
    log_handler = None
    try:
        settings = Settings.from_env()
        database = Database(settings.database_url or settings.database_path, mysql_ssl_ca=settings.mysql_ssl_ca)
        log_handler = configure_logging(database, "website")
        application = WebsiteApplication(database, timezone_name=settings.timezone,
            secure_cookie=os.environ.get("WEBSITE_COOKIE_SECURE", "").lower() in {"1", "true", "yes"})
        server = WebsiteServer((os.environ.get("WEBSITE_HOST", "127.0.0.1"), int(os.environ.get("WEBSITE_PORT", "8000"))), application)
    except (ValueError, OSError) as exc:
        logging.error("Website configuration failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
        if log_handler:
            logging.getLogger().removeHandler(log_handler)
            log_handler.close()
        return 2
    try:
        logging.info("Website listening on %s:%s", *server.server_address[:2])
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        logging.getLogger().removeHandler(log_handler)
        log_handler.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

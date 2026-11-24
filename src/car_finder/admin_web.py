"""Password-protected local administration web server."""

from __future__ import annotations

import asyncio
from datetime import datetime
from hashlib import sha256
import hmac
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import secrets
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit

from dotenv import load_dotenv

from car_finder.accounts import Accounts
from car_finder.app_logging import LEVELS, LogStore, configure_logging, error_details
from car_finder.analytics import Analytics
from car_finder.config import AgentModels, Settings, website_public_origin
from car_finder.database import Database
from car_finder.management import Management
from car_finder.marketing import Marketing
from car_finder.marketing_exports import configuration_status
from car_finder.model_settings import AgentModelStore
from car_finder.plans import PLANS
from car_finder.telegram import TelegramClient, TelegramError
from car_finder.website_store import WebsiteStore


def send_telegram(token: str, chat_id: int, text: str) -> None:
    if not token:
        raise TelegramError("sendMessage")

    async def send():
        client = TelegramClient(token)
        try:
            await client.send_message(chat_id, "Message from Car Finder admin:\n\n" + text)
        finally:
            await client.close()

    asyncio.run(send())


class AdminApplication:
    def __init__(self, database: Database, username: str, password: str, telegram_token: str = "",
                 *, timezone_name: str = "Africa/Lagos", secure_cookie: bool = False, sender=send_telegram,
                 payment_ngn_bank: str = "", payment_usd_bank: str = "", agent_models: AgentModels | None = None,
                 website_public_url: str = "https://nextline.chat"):
        if not username or len(username) > 64 or len(password) < 12:
            raise ValueError("Set ADMIN_USERNAME and an ADMIN_PASSWORD of at least 12 characters")
        self.username = username
        self.logs = LogStore(database)
        self._password = sha256(password.encode("utf-8")).digest()
        self.token = telegram_token
        self.secure_cookie = secure_cookie
        self.sender = sender
        self.website_public_url = website_public_origin(website_public_url)
        self.accounts = Accounts(database, timezone_name)
        self.website_store = WebsiteStore(database)
        self.analytics = Analytics(database)
        self.marketing = Marketing(database, timezone_name)
        self.model_store = AgentModelStore(database)
        self.agent_models = agent_models or AgentModels()
        self.management = Management(database)
        self.management.seed_bank_details(payment_ngn_bank, payment_usd_bank)
        self.management.seed_usd_prices()
        self.sessions: dict[str, tuple[str, float]] = {}
        self.attempts: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def login(self, username: str, password: str, address: str) -> tuple[str, str] | None:
        now = time.monotonic()
        with self.lock:
            attempts = [at for at in self.attempts.get(address, []) if now - at < 300]
            self.attempts[address] = attempts
            if len(attempts) >= 8:
                return None
            valid = (hmac.compare_digest(sha256(username.encode("utf-8")).digest(),
                                         sha256(self.username.encode("utf-8")).digest()) and
                     hmac.compare_digest(sha256(password.encode("utf-8")).digest(), self._password))
            if not valid:
                attempts.append(now)
                return None
            self.attempts.pop(address, None)
            self.sessions = {key: val for key, val in self.sessions.items() if val[1] > now}
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self.sessions[token] = (csrf, now + 8 * 60 * 60)
            return token, csrf

    def session(self, token: str) -> str | None:
        with self.lock:
            entry = self.sessions.get(token)
            if not entry:
                return None
            if entry[1] <= time.monotonic():
                self.sessions.pop(token, None)
                return None
            return entry[0]

    def logout(self, token: str) -> None:
        with self.lock:
            self.sessions.pop(token, None)

    def payment_settings(self) -> dict:
        return {
            "payment_settings": self.management.payment_configuration(),
            "star_prices": {code: plan.price_stars for code, plan in PLANS.items() if plan.price_stars},
            "ngn_prices": {code: plan.price_ngn for code, plan in PLANS.items() if plan.price_ngn},
        }

    def grant(self, user_id: int, code: str) -> None:
        if code not in PLANS:
            raise ValueError("Choose a valid plan")
        self.accounts.set_plan(user_id, code, None, source=f"web admin: {self.username}", extend_by_plan=True)

    def send_message(self, user_id: int, message: str) -> None:
        message_id, chat_id = self.management.outbound_message(user_id, message)
        channel = self.accounts.channel(user_id)
        try:
            if channel == "website":
                self.website_store.send_admin(user_id, message_id, message.strip())
                return
            self.sender(self.token, chat_id, message.strip())
        except Exception as exc:
            # Do not log exceptions: an HTTP exception may contain the bot token.
            code = str(exc.code) if isinstance(exc, TelegramError) and exc.code else "delivery failed"
            self.management.finish_outbound(message_id, success=False, error=code)
            raise ValueError(f"{'Website chat' if channel == 'website' else 'Telegram'} could not deliver the message. Check the user's chat and try again.") from None
        self.management.finish_outbound(message_id, success=True)

    def review_payment(self, reference: str, *, approve: bool) -> bool:
        """Commit the review, then report whether the customer notification was sent."""
        review = self.management.review_payment(reference, self.username, approve=approve)
        try:
            plan = PLANS.get(review["plan_code"])
            plan_name = plan.name if plan else review["plan_code"]
            if approve:
                expiry = datetime.fromisoformat(review["expires_at"]).astimezone(self.accounts.timezone)
                renewal = ""
                if (review.get("starts_at") and review.get("reviewed_at") and
                        datetime.fromisoformat(review["starts_at"]) > datetime.fromisoformat(review["reviewed_at"])):
                    start = datetime.fromisoformat(review["starts_at"]).astimezone(self.accounts.timezone)
                    renewal = f"Your renewed VIN allowance starts {start.strftime('%d %b %Y at %H:%M %Z')}.\n"
                message = (f"Your payment for {plan_name} has been verified.\n"
                           f"Reference: {review['reference']}\n"
                           f"Your {plan_name} plan is active until {expiry.strftime('%d %b %Y at %H:%M %Z')}.\n"
                           f"{renewal}"
                           "Use /profile to check your plan.")
            else:
                message = (f"Your payment report for {plan_name} was rejected.\n"
                           f"Reference: {review['reference']}\n"
                           "No new plan was activated. If you have already paid or need help, "
                           "send /paysupport followed by your payment reference.")
        except Exception as exc:
            # The review is already committed; never suggest that it failed or log a bot token.
            logging.getLogger(__name__).warning("Payment notification could not be confirmed (%s)", type(exc).__name__)
            return False
        try:
            recipients = [review["user_id"]]
            if self.accounts.channel(review["user_id"]) == "website":
                telegram_id = self.accounts.linked_account(review["user_id"])
                if telegram_id is not None:
                    recipients.append(telegram_id)
        except Exception as exc:
            logging.getLogger(__name__).warning("Payment notification could not be confirmed (%s)", type(exc).__name__)
            return False
        delivered = True
        for user_id in recipients:
            try:
                self.send_message(user_id, message)
            except Exception as exc:
                logging.getLogger(__name__).warning("Payment notification could not be confirmed (%s)", type(exc).__name__)
                delivered = False
        return delivered


class AdminServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, application: AdminApplication):
        self.application = application
        super().__init__(address, AdminHandler)


class AdminHandler(BaseHTTPRequestHandler):
    server: AdminServer
    server_version = "CarFinderAdmin"
    sys_version = ""

    def log_message(self, format, *args):
        # URLs and user-provided content never go into the access log.
        pass

    def _reply(self, status: int, body: bytes, kind: str = "application/json; charset=utf-8", cookie: str = "") -> None:
        path = urlsplit(self.path).path
        if path.startswith("/api/") and path not in {"/api/logs", "/api/log-settings", "/api/session"}:
            allowed = {"/api/login", "/api/logout", "/api/data", "/api/usage", "/api/grant", "/api/block",
                       "/api/messages/send", "/api/messages/read", "/api/customer/name", "/api/payment-settings",
                       "/api/payments/review", "/api/payments/stars-reviewed", "/api/model-settings"}
            logging.getLogger(__name__).debug("Admin request completed", extra={"details": {
                "method": self.command, "route": path if path in allowed else "other", "status": int(status)}})
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: dict, cookie: str = "") -> None:
        self._reply(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), cookie=cookie)

    def _token(self) -> str:
        try:
            cookie = SimpleCookie()
            cookie.load(self.headers.get("Cookie", ""))
            return cookie["carfinder_admin"].value if "carfinder_admin" in cookie else ""
        except Exception:
            return ""

    def _cookie(self, token: str, max_age: int) -> str:
        secure = "; Secure" if self.server.application.secure_cookie else ""
        return f"carfinder_admin={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}{secure}"

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 32_000 or self.headers.get_content_type() != "application/json":
                raise ValueError
            value = json.loads(self.rfile.read(length))
            if not isinstance(value, dict):
                raise ValueError
            return value
        except (ValueError, UnicodeError, json.JSONDecodeError):
            raise ValueError("Invalid request") from None

    def do_GET(self) -> None:
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            logging.getLogger(__name__).error("Admin request failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "The admin service could not load the data. Please try again."})

    def _get(self) -> None:
        parsed_url = urlsplit(self.path)
        path = parsed_url.path
        static = {"/": ("index.html", "text/html; charset=utf-8"),
                  "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                  "/styles.css": ("styles.css", "text/css; charset=utf-8")}
        if path in static:
            filename, content_type = static[path]
            self._reply(HTTPStatus.OK, (Path(__file__).parent / "web" / filename).read_bytes(), content_type)
            return
        csrf = self.server.application.session(self._token())
        if path == "/api/session":
            self._json(HTTPStatus.OK, {"authenticated": bool(csrf), "csrf": csrf})
            return
        if not csrf:
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please sign in"})
            return
        if path == "/api/data":
            app = self.server.application
            data = app.management.dashboard()
            data.update({"payments": app.management.payments(), "messages": app.management.messages(),
                         "search_usage": app.analytics.tracking.breakdown(),
                         "agent_usage": app.analytics.agent_breakdown()})
            data.update(app.payment_settings())
            self._json(HTTPStatus.OK, data)
            return
        if path == "/api/payment-settings":
            self._json(HTTPStatus.OK, self.server.application.payment_settings())
            return
        if path == "/api/model-settings":
            app = self.server.application
            self._json(HTTPStatus.OK, app.model_store.describe(app.agent_models))
            return
        if path == "/api/marketing/report":
            try:
                values = parse_qs(parsed_url.query, keep_blank_values=True)
                if any(key not in {"start", "end"} or len(value) != 1 for key, value in values.items()):
                    raise ValueError("Invalid report filters")
                result = self.server.application.marketing.report(values.get("start", [""])[0], values.get("end", [""])[0])
                result["website_public_url"] = self.server.application.website_public_url
                result["platform_connections"] = configuration_status()
                self._json(HTTPStatus.OK, result)
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if path == "/api/log-settings":
            self._json(HTTPStatus.OK, {"level": self.server.application.logs.level(), "levels": list(LEVELS)})
            return
        if path == "/api/logs":
            try:
                values = parse_qs(parsed_url.query, keep_blank_values=True)
                names = {"service", "level", "text", "request_id", "user_id", "start", "end", "before"}
                if any(key not in names or len(value) != 1 for key, value in values.items()):
                    raise ValueError("Invalid log filters")
                filters = {key: value[0] for key, value in values.items()}
                self._json(HTTPStatus.OK, self.server.application.logs.search(**filters))
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        if path == "/api/usage":
            values = parse_qs(parsed_url.query).get("user_id", [])
            if (len(values) != 1 or not values[0].isdigit() or len(values[0]) > 19
                    or int(values[0]) > 9223372036854775807):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Choose a valid user"})
                return
            self._json(HTTPStatus.OK, {"search_usage": self.server.application.analytics.tracking.breakdown(int(values[0]))})
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        app = self.server.application
        path = urlsplit(self.path).path
        try:
            body = self._body()
            if path == "/api/login":
                username, password = body.get("username"), body.get("password")
                if not isinstance(username, str) or not isinstance(password, str) or len(username) > 500 or len(password) > 500:
                    raise ValueError("Invalid credentials")
                login = app.login(username, password, self.client_address[0])
                if not login:
                    self._json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid credentials or too many attempts. Try again later."})
                    return
                token, csrf = login
                self._json(HTTPStatus.OK, {"csrf": csrf}, self._cookie(token, 8 * 60 * 60))
                return
            token = self._token()
            csrf = app.session(token)
            if not csrf:
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Please sign in"})
                return
            if not hmac.compare_digest(self.headers.get("X-CSRF-Token", ""), csrf):
                self._json(HTTPStatus.FORBIDDEN, {"error": "Invalid request token"})
                return
            if path == "/api/logout":
                app.logout(token)
                self._json(HTTPStatus.OK, {"ok": True}, self._cookie("", 0))
                return
            if path == "/api/log-settings":
                old = app.logs.level()
                level = app.logs.set_level(body.get("level"))
                logging.getLogger(__name__).warning("System log level changed", extra={"details": {"previous": old, "level": level}})
                self._json(HTTPStatus.OK, {"ok": True, "level": level})
                return
            if path == "/api/model-settings":
                app.model_store.save(body.get("models"))
                logging.getLogger(__name__).info("Agent model settings changed", extra={"details": {
                    "actor": app.username, "models": body["models"]}})
                self._json(HTTPStatus.OK, {"ok": True, **app.model_store.describe(app.agent_models)})
                return
            if path == "/api/marketing/spend":
                app.marketing.save_spend(body)
                self._json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/payment-settings":
                app.management.save_payment_configuration(body)
            elif path == "/api/payments/review":
                reference, approve = body.get("reference"), body.get("approve")
                if not isinstance(reference, str) or type(approve) is not bool:
                    raise ValueError("Invalid payment review")
                notification_sent = app.review_payment(reference, approve=approve)
                self._json(HTTPStatus.OK, {"ok": True, "notification_sent": notification_sent})
                return
            elif path == "/api/payments/stars-reviewed":
                reference = body.get("reference")
                if not isinstance(reference, str) or not 1 <= len(reference) <= 255:
                    raise ValueError("Invalid payment reference")
                app.management.stars.acknowledge_issue(reference, app.username)
            elif path in {"/api/grant", "/api/block", "/api/messages/send", "/api/messages/read", "/api/customer/name"}:
                if type(body.get("user_id")) is not int:
                    raise ValueError("Choose a valid user")
                user_id = body["user_id"]
                if path == "/api/grant":
                    app.grant(user_id, body.get("plan", ""))
                elif path == "/api/customer/name":
                    if not isinstance(body.get("name"), str):
                        raise ValueError("Enter the customer's name")
                    app.accounts.update_name(user_id, body["name"], actor=app.username)
                elif path == "/api/block":
                    if type(body.get("blocked")) is not bool:
                        raise ValueError("Invalid block state")
                    app.accounts.set_blocked(user_id, body["blocked"], actor=app.username)
                elif path == "/api/messages/send":
                    if not isinstance(body.get("message"), str):
                        raise ValueError("Write a message")
                    app.send_message(user_id, body["message"])
                else:
                    app.management.mark_messages_read(user_id)
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
                return
            self._json(HTTPStatus.OK, {"ok": True})
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            logging.getLogger(__name__).error("Admin request failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "The request could not be completed"})


def main() -> int:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for name in ("httpx", "httpx2", "httpcore", "httpcore2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    env = dict(os.environ)
    if not env.get("TELEGRAM_BOT_TOKEN", "").strip():
        env["TELEGRAM_BOT_TOKEN"] = "unused"
    if not env.get("OPENAI_API_KEY", "").strip():
        env["OPENAI_API_KEY"] = "unused"
    log_handler = None
    try:
        settings = Settings.from_env(env)
        database = Database(settings.database_url or settings.database_path, mysql_ssl_ca=settings.mysql_ssl_ca)
        log_handler = configure_logging(database, "admin")
        app = AdminApplication(database,
                               env.get("ADMIN_USERNAME", ""), env.get("ADMIN_PASSWORD", ""),
                               os.environ.get("TELEGRAM_BOT_TOKEN", ""), timezone_name=settings.timezone,
                               secure_cookie=env.get("ADMIN_COOKIE_SECURE", "").lower() in {"1", "true", "yes"},
                               payment_ngn_bank=settings.payment_ngn_bank, payment_usd_bank=settings.payment_usd_bank,
                               agent_models=settings.agent_models, website_public_url=settings.website_public_url)
        server = AdminServer((env.get("ADMIN_HOST", "127.0.0.1"), int(env.get("ADMIN_PORT", "8080"))), app)
    except (ValueError, OSError) as exc:
        logging.getLogger(__name__).error("Admin configuration failed (%s)", type(exc).__name__, extra={"details": error_details(exc)})
        if log_handler:
            logging.getLogger().removeHandler(log_handler)
            log_handler.close()
        print(f"Admin configuration error: {exc}", file=sys.stderr)
        return 2
    try:
        logging.info("Admin page listening on %s:%s", *server.server_address[:2])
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

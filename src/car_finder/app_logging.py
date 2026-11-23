"""Shared, privacy-conscious application logs for the bot and web services."""
from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
import json
import logging
from logging import Handler
from pathlib import Path
import queue
import re
import sys
import threading
import time
import traceback
from urllib.parse import urlsplit, urlunsplit

from car_finder.database import Database

TRACE = 5
logging.addLevelName(TRACE, "TRACE")
LEVELS = {"TRACE": TRACE, "DEBUG": logging.DEBUG, "INFO": logging.INFO,
          "WARNING": logging.WARNING, "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL}
SERVICES = {"bot", "website", "admin"}
_context: ContextVar[dict] = ContextVar("car_finder_log_context", default={})
_SECRET_KEY = re.compile(r"^(?:.*(?:password|secret|authorization|cookie|csrf|verification[_-]code|api[_-]key|credentials).*|.*[_-]token|pass|key|otp|token|payload)$", re.I)
_URL = re.compile(r"https?://[^\s\"'<>]+", re.I)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_KEY_VALUE = re.compile(r"(?i)\b(password|pass|secret|authorization|api[_-]?key|access[_-]?token|refresh[_-]?token|token|otp|verification[ _-]?code)\s*(?:[:=]|\bis\b)\s*[^\s,;&]+")
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_OPENAI_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b")
_TELEGRAM_KEY = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")


def _safe_url(match: re.Match) -> str:
    try:
        parts = urlsplit(match.group())
        host = parts.hostname or ""
        path = re.sub(r"(?i)/bot[^/]+", "/bot[redacted]", parts.path)
        return urlunsplit((parts.scheme, host, path, "[redacted]" if parts.query else "", ""))
    except ValueError:
        return "[redacted URL]"


def safe_text(value: object, limit: int = 8000) -> str:
    text = str(value)
    text = _URL.sub(_safe_url, text)
    text = _BEARER.sub("Bearer [redacted]", text)
    text = _KEY_VALUE.sub(lambda match: match.group(1) + "=[redacted]", text)
    text = _OPENAI_KEY.sub("[redacted key]", text)
    text = _TELEGRAM_KEY.sub("[redacted token]", text)
    text = _EMAIL.sub("[redacted email]", text)
    return text[:limit] + ("… [truncated]" if len(text) > limit else "")


def safe_data(value: object, depth: int = 0):
    if depth > 8:
        return "[truncated]"
    if isinstance(value, dict):
        return {safe_text(key, 100): "[redacted]" if _SECRET_KEY.fullmatch(str(key)) else safe_data(item, depth + 1)
                for key, item in list(value.items())[:100]}
    if isinstance(value, (list, tuple, set)):
        return [safe_data(item, depth + 1) for item in list(value)[:100]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return safe_text(value, 4000)


def error_details(exc: BaseException) -> dict:
    """Retain useful stack locations, but never exception messages or request URLs."""
    chain, current, seen = [], exc, set()
    while current and id(current) not in seen and len(chain) < 5:
        seen.add(id(current))
        chain.append({"type": type(current).__name__, "frames": [
            {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
            for frame in traceback.extract_tb(current.__traceback__)[-15:]
        ]})
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return {"exceptions": chain}


def set_log_context(**values):
    return _context.set({**_context.get(), **values})


def reset_log_context(token) -> None:
    _context.reset(token)


class LogStore:
    def __init__(self, database: Database):
        self.db = database
        with database.transaction(write=True) as q:
            q.execute("CREATE TABLE IF NOT EXISTS application_settings (setting_key VARCHAR(80) PRIMARY KEY, setting_value VARCHAR(100) NOT NULL)")
            id_column = "BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY" if database.mysql else "INTEGER PRIMARY KEY AUTOINCREMENT"
            details_type = "LONGTEXT" if database.mysql else "TEXT"
            indexes = (", INDEX app_logs_time (created_at), INDEX app_logs_service_id (service, log_id), "
                       "INDEX app_logs_request_id (request_id, log_id), INDEX app_logs_user_id (user_id, log_id)") if database.mysql else ""
            q.execute(f"""CREATE TABLE IF NOT EXISTS application_logs (
                log_id {id_column}, created_at VARCHAR(40) NOT NULL, service VARCHAR(16) NOT NULL,
                level VARCHAR(12) NOT NULL, logger VARCHAR(160) NOT NULL, message TEXT NOT NULL,
                request_id VARCHAR(100), user_id BIGINT, details {details_type} NOT NULL{indexes}
            )""")
            if not database.mysql:
                q.execute("CREATE INDEX IF NOT EXISTS app_logs_time ON application_logs(created_at)")
                q.execute("CREATE INDEX IF NOT EXISTS app_logs_service_id ON application_logs(service, log_id)")
                q.execute("CREATE INDEX IF NOT EXISTS app_logs_request_id ON application_logs(request_id, log_id)")
                q.execute("CREATE INDEX IF NOT EXISTS app_logs_user_id ON application_logs(user_id, log_id)")
            q.execute(database.ignore_insert + " INTO application_settings(setting_key, setting_value) VALUES (?, ?)", ("log_level", "INFO"))

    def level(self) -> str:
        with self.db.transaction() as q:
            row = q.execute("SELECT setting_value FROM application_settings WHERE setting_key=?", ("log_level",)).fetchone()
        return row["setting_value"] if row and row["setting_value"] in LEVELS else "INFO"

    def set_level(self, value: object) -> str:
        if not isinstance(value, str) or value not in LEVELS:
            raise ValueError("Choose TRACE, DEBUG, INFO, WARNING, ERROR or CRITICAL")
        with self.db.transaction(write=True) as q:
            q.execute("UPDATE application_settings SET setting_value=? WHERE setting_key=?", (value, "log_level"))
        return value

    def write(self, entries: list[dict]) -> None:
        if not entries:
            return
        with self.db.transaction(write=True) as q:
            for entry in entries:
                q.execute("""INSERT INTO application_logs(created_at,service,level,logger,message,request_id,user_id,details)
                             VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                          (entry["created_at"], entry["service"], entry["level"], entry["logger"], entry["message"],
                           entry.get("request_id"), entry.get("user_id"), json.dumps(entry.get("details", {}), ensure_ascii=False)))

    def prune(self, days: int = 30) -> None:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="milliseconds")
        with self.db.transaction(write=True) as q:
            q.execute("DELETE FROM application_logs WHERE created_at < ?", (cutoff,))

    def search(self, *, service: str = "bot", level: str = "", text: str = "", request_id: str = "",
               user_id: str = "", start: str = "", end: str = "", before: str = "", limit: int = 100) -> dict:
        if service not in SERVICES | {"all"}:
            raise ValueError("Choose bot, website, admin or all services")
        if level and level not in LEVELS:
            raise ValueError("Choose a valid log level")
        if len(text) > 200 or len(request_id) > 100:
            raise ValueError("Log filter is too long")
        if user_id and (not user_id.lstrip("-").isdigit() or len(user_id.lstrip("-")) > 19 or not -(2**63) <= int(user_id) < 2**63):
            raise ValueError("Enter a valid user ID")
        if before and (not before.isdigit() or len(before) > 19 or int(before) >= 2**63):
            raise ValueError("Invalid log page")
        if type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError("Invalid log page size")
        dates = []
        for value in (start, end):
            if value:
                try:
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        raise ValueError
                    dates.append(parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds"))
                except (ValueError, OverflowError):
                    raise ValueError("Enter valid date and time filters with a time zone") from None
            else:
                dates.append("")
        if all(dates) and dates[0] > dates[1]:
            raise ValueError("Start time must be before end time")
        clauses, params = [], []
        for condition, value in (("service=?", service if service != "all" else ""), ("level=?", level),
                                 ("request_id=?", request_id), ("user_id=?", int(user_id) if user_id else ""),
                                 ("created_at>=?", dates[0]), ("created_at<=?", dates[1]),
                                 ("log_id<?", int(before) if before else "")):
            if value != "":
                clauses.append(condition); params.append(value)
        if text:
            escaped = text.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            clauses.append("(message LIKE ? ESCAPE '!' OR details LIKE ? ESCAPE '!' OR logger LIKE ? ESCAPE '!')")
            params.extend(["%" + escaped + "%"] * 3)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.db.transaction() as q:
            rows = q.execute("SELECT * FROM application_logs" + where + " ORDER BY log_id DESC LIMIT ?", (*params, limit + 1)).fetchall()
        items = [dict(row) for row in rows[:limit]]
        for item in items:
            try:
                item["details"] = json.loads(item["details"])
            except (TypeError, ValueError):
                item["details"] = {}
        return {"logs": items, "next_before": items[-1]["log_id"] if len(rows) > limit else None}


class SharedLogHandler(Handler):
    """A bounded background writer; failures never interrupt customer requests."""
    def __init__(self, store: LogStore, service: str, *, poll_seconds: float = 2.0):
        super().__init__(TRACE)
        if service not in SERVICES:
            raise ValueError("Invalid log service")
        self.store, self.service, self.poll_seconds = store, service, poll_seconds
        self.threshold = LEVELS[store.level()]
        self.queue: queue.Queue = queue.Queue(maxsize=10000)
        self.stopping = threading.Event()
        self.dropped = 0
        self.thread = threading.Thread(target=self._run, name="application-log-writer", daemon=True)
        self.thread.start()

    def enabled(self, record: logging.LogRecord) -> bool:
        return record.levelno >= self.threshold and (record.name == "root" or record.name.startswith("car_finder"))

    def emit(self, record: logging.LogRecord) -> None:
        if not self.enabled(record):
            return
        try:
            context = _context.get()
            details = getattr(record, "details", {})
            entry = {"created_at": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
                     "service": self.service, "level": record.levelname, "logger": safe_text(record.name, 160),
                     "message": safe_text(record.getMessage()), "request_id": context.get("request_id"),
                     "user_id": context.get("user_id"), "details": safe_data(details)}
            self.queue.put_nowait(entry)
        except queue.Full:
            self.dropped += 1
            if self.dropped == 1:
                print("Application log queue is full; log entries are being dropped.", file=sys.stderr)
        except Exception:
            print("Application log entry could not be prepared.", file=sys.stderr)

    def _run(self) -> None:
        next_poll = next_prune = 0.0
        while not self.stopping.is_set() or not self.queue.empty():
            now = time.monotonic()
            if now >= next_poll:
                try:
                    self.threshold = LEVELS[self.store.level()]
                except Exception:
                    pass  # Keep the last known level if the database is unavailable.
                next_poll = now + self.poll_seconds
            if now >= next_prune:
                try:
                    self.store.prune()
                except Exception:
                    pass
                next_prune = now + 3600
            try:
                entry = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            batch = [entry]
            while len(batch) < 100:
                try:
                    batch.append(self.queue.get_nowait())
                except queue.Empty:
                    break
            try:
                self.store.write(batch)
            except Exception:
                print(f"Application log storage unavailable; {len(batch)} entries could not be saved.", file=sys.stderr)
            finally:
                for _ in batch:
                    self.queue.task_done()

    def close(self) -> None:
        self.stopping.set()
        if self.thread.is_alive():
            self.thread.join(timeout=5)
        super().close()


def configure_logging(database: Database, service: str) -> SharedLogHandler:
    store = LogStore(database)
    handler = SharedLogHandler(store, service)
    root = logging.getLogger()
    root.setLevel(TRACE)
    for previous in list(root.handlers):
        root.removeHandler(previous)
        previous.close()
    console = logging.StreamHandler()
    console.setLevel(TRACE)
    console.addFilter(handler.enabled)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(console)
    root.addHandler(handler)
    # Third-party HTTP and agent SDK logs can contain tokens, request bodies and URLs.
    for name in ("httpx", "httpx2", "httpcore", "httpcore2", "openai", "openai.agents"):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    return handler

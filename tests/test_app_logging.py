from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from car_finder.app_logging import (LEVELS, TRACE, LogStore, SharedLogHandler,
                                    reset_log_context, safe_data, safe_text, set_log_context)
from car_finder.database import Database


def record(level, message, details=None):
    item = logging.LogRecord("car_finder.agent", level, __file__, 1, message, (), None)
    item.details = details or {}
    return item


def entry(service, level, message, *, user=123, request="telegram:7", details=None, when=None):
    return {"created_at": (when or datetime.now(timezone.utc)).isoformat(timespec="milliseconds"),
            "service": service, "level": level, "logger": "car_finder.agent", "message": message,
            "request_id": request, "user_id": user, "details": details or {}}


class SharedLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "logs.db")
        self.store = LogStore(self.db)

    def tearDown(self):
        self.temp.cleanup()

    def test_level_changes_apply_to_separate_services_and_trace_includes_all_levels(self):
        bot = SharedLogHandler(self.store, "bot", poll_seconds=0.03)
        site = SharedLogHandler(LogStore(self.db), "website", poll_seconds=0.03)
        try:
            bot.emit(record(TRACE, "not recorded"))
            self.store.set_level("TRACE")
            deadline = time.monotonic() + 3
            while (bot.threshold != TRACE or site.threshold != TRACE) and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual((bot.threshold, site.threshold), (TRACE, TRACE))
            context = set_log_context(request_id="telegram:7", user_id=123)
            try:
                for level in LEVELS.values():
                    bot.emit(record(level, logging.getLevelName(level), {"level_value": level}))
                site.emit(record(logging.INFO, "website event"))
            finally:
                reset_log_context(context)
            bot.queue.join()
            site.queue.join()
            entries = self.store.search(service="bot")["logs"]
            self.assertEqual({row["level"] for row in entries}, set(LEVELS))
            self.assertEqual({row["request_id"] for row in entries}, {"telegram:7"})
            self.assertEqual({row["user_id"] for row in entries}, {123})
            self.assertNotIn("not recorded", [row["message"] for row in entries])
            self.assertEqual(self.store.search(service="website")["logs"][0]["message"], "website event")
            self.store.set_level("ERROR")
            deadline = time.monotonic() + 3
            while (bot.threshold != logging.ERROR or site.threshold != logging.ERROR) and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertEqual((bot.threshold, site.threshold), (logging.ERROR, logging.ERROR))
            bot.emit(record(logging.INFO, "suppressed"))
            bot.emit(record(logging.ERROR, "saved error"))
            bot.queue.join()
            self.assertNotIn("suppressed", [row["message"] for row in self.store.search()["logs"]])
            self.assertEqual(self.store.search(level="ERROR")["logs"][0]["message"], "saved error")
        finally:
            bot.close()
            site.close()

    def test_filter_paging_and_retention(self):
        now = datetime.now(timezone.utc)
        self.store.write([
            entry("bot", "INFO", "old", when=now - timedelta(days=31)),
            entry("website", "ERROR", "website request", user=-1, request="website:9", when=now - timedelta(hours=2)),
            entry("bot", "ERROR", "search failed", details={"site": "cars.com"}, when=now - timedelta(hours=1)),
            entry("bot", "DEBUG", "search started", details={"site": "jiji.ng"}, when=now),
        ])
        self.assertEqual([row["message"] for row in self.store.search()["logs"]], ["search started", "search failed", "old"])
        self.assertEqual(self.store.search(service="website", user_id="-1")["logs"][0]["request_id"], "website:9")
        self.assertEqual(self.store.search(service="all", level="ERROR", text="cars.com")["logs"][0]["message"], "search failed")
        self.assertEqual(len(self.store.search(service="all", request_id="telegram:7", start=(now - timedelta(minutes=5)).isoformat())["logs"]), 1)
        first = self.store.search(service="all", limit=2)
        second = self.store.search(service="all", limit=2, before=str(first["next_before"]))
        self.assertEqual(len(first["logs"]), 2)
        self.assertEqual(len(second["logs"]), 2)
        self.assertFalse(set(row["log_id"] for row in first["logs"]) & set(row["log_id"] for row in second["logs"]))
        self.assertEqual(self.store.search(service="all", text="%")['logs'], [])
        self.store.prune()
        self.assertNotIn("old", [row["message"] for row in self.store.search()["logs"]])
        for filters in ({"service": "bogus"}, {"level": "NOPE"}, {"user_id": "1 OR 1=1"},
                        {"before": "-1"}, {"start": "2026-01-01"}, {"limit": 201}):
            with self.subTest(filters=filters), self.assertRaises(ValueError):
                self.store.search(**filters)

    def test_secrets_are_removed_from_persisted_messages_and_details(self):
        handler = SharedLogHandler(self.store, "bot", poll_seconds=.05)
        try:
            handler.emit(record(logging.ERROR,
                "password=hunter2 Bearer topsecret sk-abcdefghijklmnopqrst contact@example.com https://example.com/x?api_key=123",
                {"telegram_token": "12345678:abcdefghijklmnopqrstuv", "verification_code": "123456",
                 "items": [{"api_key": "somekey", "url": "https://api.example.com/v?access_token=secret"}]}))
            handler.queue.join()
            item = self.store.search()["logs"][0]
            encoded = json.dumps(item)
            for secret in ("hunter2", "topsecret", "sk-abcdefghijklmnopqrst", "contact@example.com",
                           "12345678:abcdefghijklmnopqrstuv", "123456", "somekey", "access_token=secret", "api_key=123"):
                self.assertNotIn(secret, encoded)
            self.assertEqual(item["details"]["verification_code"], "[redacted]")
        finally:
            handler.close()

    def test_safe_text_keeps_ordinary_search_terms(self):
        self.assertIn("GLE 450 in Lagos", safe_text("Search: GLE 450 in Lagos"))
        self.assertEqual(safe_data({"input_tokens": 12, "openai_api_key": "abc"})["openai_api_key"], "[redacted]")
        data = safe_data({"search_pass": 2, "pass": "password-value"})
        self.assertEqual(data["search_pass"], 2)
        self.assertEqual(data["pass"], "[redacted]")


if __name__ == "__main__":
    unittest.main()

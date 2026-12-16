import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.agent import AgentExecutionError, CarFinderAgent, SearchAnswer
from car_finder.service import ConversationService, worker
from car_finder.storage import Inbox, elapsed_since_enqueue_ms, queued_update
from test_market_search import ScriptedModel, candidate, criteria, market
from test_telegram import update


class DelayedModel(ScriptedModel):
    def __init__(self, steps, delay):
        super().__init__(steps)
        self.delay = delay

    async def get_response(self, *args, **kwargs):
        await asyncio.sleep(self.delay)
        return await super().get_response(*args, **kwargs)


class SearchLatencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_records_separate_interpreter_and_marketplace_times(self):
        url = "https://dealer.example/car/1"
        listing = candidate(url).model_copy(update={"location_match": "match", "country_code": "CA"})
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
            finder.criteria_agent.model = DelayedModel([(criteria(market()), [], [])], 0.02)
            finder.agent.model = search = DelayedModel([
                (SearchAnswer(kind="results", message="", listings=[listing]), [url], []),
            ], 0.04)
            with self.assertLogs("car_finder.agent", level="INFO") as logs:
                reply = await finder.run(1, 1, "Toyota RAV4 Canada")

            self.assertEqual(reply.result_count, 1)
            self.assertEqual(len(search.inputs), 1)
            self.assertIn("at least 20 distinct matching", search.instructions[0])
            self.assertIn("without continuing to search for additional listings", search.instructions[0])
            timing = next(record.details for record in logs.records if record.msg == "Search timings")
            self.assertGreaterEqual(timing["criteria_ms"], 15)
            self.assertGreaterEqual(timing["marketplace_ms"], 35)
            self.assertGreaterEqual(timing["filtering_ms"], 0)
            self.assertIsNone(timing["conversation_ms"])
            self.assertGreaterEqual(timing["total_ms"], timing["criteria_ms"] + timing["marketplace_ms"] - 1)

    async def test_failed_marketplace_call_still_records_elapsed_time(self):
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), "test")
            finder.criteria_agent.model = DelayedModel([(criteria(market()), [], [])], 0.01)
            finder.agent.model = DelayedModel([], 0.02)
            with self.assertLogs("car_finder.agent", level="INFO") as logs:
                with self.assertRaises(AgentExecutionError):
                    await finder.run(1, 1, "Toyota RAV4 Canada")
            timing = next(record.details for record in logs.records if record.msg == "Search timings")
            self.assertGreaterEqual(timing["marketplace_ms"], 15)
            self.assertIsNone(timing["filtering_ms"])

    async def test_worker_logs_queue_processing_and_delivery_times(self):
        class Finder:
            async def reply(self, chat, user, text):
                await asyncio.sleep(0.02)
                return "Results ready"

        class Bot:
            def __init__(self):
                self.sent = asyncio.Event()

            async def typing(self, chat):
                pass

            async def send_message(self, chat, text):
                self.sent.set()

        with TemporaryDirectory() as directory:
            inbox = Inbox(Path(directory) / "queue.db")
            inbox.ingest([update(1, 42, "Find a car")])
            bot = Bot()
            with self.assertLogs("car_finder.service", level="INFO") as logs:
                task = asyncio.create_task(worker(inbox, ConversationService(Finder()), bot))
                try:
                    await asyncio.wait_for(bot.sent.wait(), timeout=2)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    inbox.close()

            claims = [record.details for record in logs.records if record.msg == "Inbox item claimed"]
            self.assertEqual([claim["phase"] for claim in claims], ["prepare", "deliver"])
            self.assertGreaterEqual(claims[0]["time_since_enqueue_ms"], 0)
            prepared = next(record.details for record in logs.records if record.msg == "Reply prepared for delivery")
            delivered = next(record.details for record in logs.records if record.msg == "Reply delivered")
            self.assertGreaterEqual(prepared["processing_ms"], 15)
            self.assertGreaterEqual(delivered["time_since_enqueue_ms"], prepared["processing_ms"] - 1)
            self.assertGreaterEqual(delivered["delivery_ms"], 0)


class QueueTimestampTests(unittest.TestCase):
    def test_legacy_and_invalid_timestamps_are_not_reported(self):
        for value in ({}, {"_enqueued_at": "invalid"}, {"_enqueued_at": -1},
                      {"_enqueued_at": float("nan")}, {"_enqueued_at": float("inf")}):
            self.assertIsNone(elapsed_since_enqueue_ms(value))
        original = {"message": "hello", "_enqueued_at": -1}
        stamped = queued_update(original)
        self.assertEqual(original["_enqueued_at"], -1)
        self.assertGreaterEqual(elapsed_since_enqueue_ms(stamped), 0)

    def test_timestamp_survives_preparation_and_retry(self):
        with TemporaryDirectory() as directory:
            inbox = Inbox(Path(directory) / "queue.db")
            try:
                inbox.ingest([update(1, 42, "Find a car")])
                first = inbox.claim()
                timestamp = first.payload["_enqueued_at"]
                inbox.retry(1)
                retried = inbox.claim()
                self.assertEqual(retried.payload["_enqueued_at"], timestamp)
                inbox.prepare(1, "Results ready")
                ready = inbox.claim()
                self.assertEqual(ready.payload["_enqueued_at"], timestamp)
            finally:
                inbox.close()

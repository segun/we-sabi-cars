from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import httpx2
from agents.models.openai_responses import OpenAIResponsesModel
from openai import AsyncOpenAI

from car_finder.accounts import Accounts
from car_finder.agent import CarFinderAgent, ScheduleInterpretation, ScheduleReply
from car_finder.analytics import Analytics, RunUsage
from car_finder.database import Database
from car_finder.schedules import Schedules
from car_finder.service import ConversationService
from car_finder.topics import ambiguous_schedule_time, is_schedule_request


def update(number: int, text: str) -> dict:
    return {"update_id": number, "message": {
        "chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": text,
    }}


def interpretation(action="create", **kwargs):
    data = {"action": action, "message": "", "frequency": "daily", "local_time": "07:00",
            "timezone_name": None, "criteria": "2021 GLE 450 in Lagos under ₦90m"}
    data.update(kwargs)
    return ScheduleInterpretation(**data)


class FakeScheduleAgent:
    model = "gpt-6.2-astra"

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    async def interpret_schedule(self, chat_id, user_id, text):
        self.calls.append(text)
        return ScheduleReply(self.answers.pop(0), RunUsage())

    async def reset(self, chat_id, user_id):
        pass


class NaturalScheduleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        database = Database(Path(self.temp.name) / "product.db")
        self.accounts = Accounts(database)
        self.schedules = Schedules(database)
        self.analytics = Analytics(database)
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olusegun Akintayo")
        self.accounts.save_email(42, "customer@example.com")
        self.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=30))

    def tearDown(self):
        self.temp.cleanup()

    def service(self, *answers):
        agent = FakeScheduleAgent(answers)
        return agent, ConversationService(agent, accounts=self.accounts, analytics=self.analytics,
                                           schedules=self.schedules)

    async def test_natural_request_creates_one_daily_job_and_is_idempotent(self):
        agent, service = self.service(interpretation())
        request = update(100, "Search for a 2021 GLE 450 in Lagos under ₦90m every day at 7am")
        _, message = await service.respond(request)
        self.assertIn("Olusegun Akintayo", message)
        self.assertIn("07:00 Africa/Lagos", message)
        self.assertIn("2021 GLE 450 in Lagos under ₦90m", message)
        self.assertEqual(len(self.schedules.list_for_user(42)), 1)
        _, retry = await service.respond(request)
        self.assertEqual(message, retry)
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual(len(self.schedules.list_for_user(42)), 1)
        self.assertEqual(self.accounts.used_today(42), 0)

    async def test_expired_key_does_not_save_a_schedule_or_leak_credentials(self):
        def denied(request):
            return httpx2.Response(401, json={"error": {
                "code": "expired_secret_key", "type": "invalid_request_error",
                "message": "Expired key sk-secret-material-do-not-log",
            }})

        request = update(200, "find me a mercedex benz gle 450 not more than 75 million naira in Lagos. "
                         "report to me everyday at 10am with your findings")
        request["_channel"] = "website"
        self.accounts.set_plan(42, "tier3_monthly", datetime.now(timezone.utc) + timedelta(days=30))
        agent = CarFinderAgent(str(Path(self.temp.name) / "product.db"), "gpt-6-luna")
        service = ConversationService(agent, accounts=self.accounts, analytics=self.analytics, schedules=self.schedules)
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(denied)) as transport:
            client = AsyncOpenAI(api_key="test", http_client=transport, max_retries=0)
            agent.schedule_agent.model = OpenAIResponsesModel("gpt-6-luna", client)
            with self.assertLogs("car_finder", level="ERROR") as logs:
                _, response = await service.respond(request)
            self.assertEqual(len(logs.records), 1)
            self.assertIn("OpenAI 401, expired_secret_key", logs.output[0])
            self.assertIn("OPENAI_API_KEY", logs.output[0])
            self.assertNotIn("secret-material", str(logs.output) + str(logs.records[0].details) + response)
            self.assertNotIn("OpenAI", response)
            self.assertIn("No new search was scheduled", response)
            self.assertEqual(self.schedules.list_for_user(42), [])
            self.assertEqual(self.accounts.used_today(42), 0)
            agent.criteria_agent.model = agent.schedule_agent.model
            with self.assertLogs("car_finder", level="ERROR") as search_logs:
                _, message = await service.respond(update(201, "Find a Mercedes-Benz GLE 450 in Lagos"))
            self.assertIn("temporarily unavailable", message)
            self.assertIn("expired_secret_key", search_logs.output[0])
            self.assertEqual(self.accounts.used_today(42), 0)

        agent, service = self.service(interpretation(local_time="10:00", criteria="Mercedes-Benz GLE 450 in Lagos up to ₦75m"))
        request["update_id"] = 202
        _, confirmation = await service.respond(request)
        self.assertIn("10:00 Africa/Lagos", confirmation)
        self.assertEqual((await service.respond(request))[1], confirmation)
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual(len(self.schedules.list_for_user(42)), 1)

    async def test_failed_schedule_resume_keeps_the_pending_request(self):
        _, service = self.service()
        self.schedules.save_upgrade_request(42, "telegram:80", "Find a GLE 450 in Lagos every day at 10am")
        with self.assertLogs("car_finder.service", level="ERROR"):
            _, message = await service.respond(update(81, "/resume_schedule"))
        self.assertIn("No new search was scheduled", message)
        self.assertIsNotNone(self.schedules.upgrade_request(42))
        _, service = self.service(interpretation(local_time="10:00"))
        _, confirmation = await service.respond(update(82, "/resume_schedule"))
        self.assertIn("10:00 Africa/Lagos", confirmation)
        self.assertIsNone(self.schedules.upgrade_request(42))

    async def test_previous_search_and_explicit_timezone(self):
        self.accounts.set_context(42, has_car_context=True, awaiting_clarification=False)
        agent, service = self.service(interpretation(timezone_name="Europe/London"))
        _, message = await service.respond(update(101, "Send me this search every day at 7am London time"))
        self.assertIn("07:00 Europe/London", message)
        self.assertEqual(self.schedules.list_for_user(42)[0]["timezone_name"], "Europe/London")
        self.assertEqual(len(agent.calls), 1)

    async def test_missing_time_can_be_supplied_in_the_next_message(self):
        agent, service = self.service(
            interpretation("clarification", message="What time each day?", local_time=None),
            interpretation(),
        )
        _, question = await service.respond(update(102, "Schedule a GLE 450 search every day"))
        self.assertIn("What time", question)
        self.assertTrue(self.schedules.has_draft(42))
        _, off_topic = await service.respond(update(103, "What is the weather in Lagos?"))
        self.assertIn("only help with cars", off_topic)
        self.assertEqual(len(agent.calls), 1)
        _, confirmation = await service.respond(update(104, "7am"))
        self.assertIn("07:00 Africa/Lagos", confirmation)
        self.assertFalse(self.schedules.has_draft(42))
        _, retry = await service.respond(update(104, "7am"))
        self.assertEqual(confirmation, retry)
        self.assertEqual(len(agent.calls), 2)
        self.assertEqual(len(self.schedules.list_for_user(42)), 1)

    async def test_free_plan_and_unsupported_frequency_do_not_call_agent(self):
        agent, service = self.service()
        self.accounts.set_plan(42, "free", None)
        _, denied = await service.respond(update(105, "Find a GLE 450 every day at 7am"))
        self.assertIn("scheduled searches", denied)
        self.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=30))
        _, unsupported = await service.respond(update(106, "Find a GLE 450 every Tuesday at 7am"))
        self.assertIn("aren't supported", unsupported)
        self.assertEqual(agent.calls, [])
        self.assertEqual(self.schedules.list_for_user(42), [])

    async def test_ambiguous_time_does_not_create_a_schedule(self):
        agent, service = self.service(interpretation())
        _, answer = await service.respond(update(107, "Find a GLE 450 every day at 7"))
        self.assertIn("AM or PM", answer)
        self.assertTrue(self.schedules.has_draft(42))
        self.assertEqual(self.schedules.list_for_user(42), [])

    async def test_ambiguity_is_remembered_across_other_followup_details(self):
        agent, service = self.service(
            interpretation("clarification", message="Which car?", criteria=None),
            interpretation(),
            interpretation(local_time="19:00"),
        )
        _, first = await service.respond(update(110, "Schedule my search every day at 7"))
        self.assertIn("Which car", first)
        self.assertTrue(self.schedules.draft_needs_meridiem(42))
        _, second = await service.respond(update(111, "A 2021 GLE 450 in Lagos under ₦90m"))
        self.assertIn("AM or PM", second)
        self.assertEqual(self.schedules.list_for_user(42), [])
        _, final = await service.respond(update(112, "PM"))
        self.assertIn("19:00 Africa/Lagos", final)
        self.assertFalse(self.schedules.has_draft(42))

    async def test_invalid_timezone_and_cancelled_setup(self):
        agent, service = self.service(interpretation(timezone_name="not/a-zone"))
        _, answer = await service.respond(update(108, "Find a GLE 450 every day at 7am"))
        self.assertIn("valid time zone", answer)
        self.assertTrue(self.schedules.has_draft(42))
        _, answer = await service.respond(update(109, "/cancel"))
        self.assertIn("cancelled", answer)
        self.assertFalse(self.schedules.has_draft(42))
        self.assertEqual(self.schedules.list_for_user(42), [])

    async def test_information_answer_cannot_claim_a_search_was_scheduled(self):
        agent, service = self.service(interpretation("information", message="I have scheduled it."))
        _, answer = await service.respond(update(113, "How can I schedule a car search?"))
        self.assertIn("every day", answer)
        self.assertNotIn("I have scheduled it", answer)
        self.assertEqual(self.schedules.list_for_user(42), [])

    def test_language_detection_avoids_unrelated_scheduled_reminders(self):
        self.assertTrue(is_schedule_request("Send me this search every day at 7am", has_car_context=True))
        self.assertTrue(is_schedule_request("Every morning at 7am", has_car_context=True))
        self.assertTrue(is_schedule_request("Notify me every morning at 7am", has_car_context=True))
        self.assertTrue(is_schedule_request("Send me updates each morning at 7am", has_car_context=True))
        self.assertTrue(is_schedule_request("Run this search at 7am", has_car_context=True))
        self.assertTrue(is_schedule_request("At 7am every day", has_car_context=True))
        self.assertTrue(is_schedule_request("Keep looking every morning at 7am", has_car_context=True))
        self.assertFalse(is_schedule_request("Remind me to drink water every day", has_car_context=True))
        self.assertFalse(is_schedule_request("Schedule a meeting every day", has_car_context=True))
        self.assertTrue(ambiguous_schedule_time("Every day at 7"))
        self.assertTrue(ambiguous_schedule_time("Every day at 11:30"))
        self.assertFalse(ambiguous_schedule_time("Every day at 13:30"))
        self.assertFalse(ambiguous_schedule_time("Every day at 7:00pm"))
        self.assertFalse(ambiguous_schedule_time("Every morning at 7"))


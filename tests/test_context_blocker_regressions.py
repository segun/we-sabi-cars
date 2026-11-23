from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.accounts import Accounts
from car_finder.agent import AgentReply, ScheduleInterpretation, ScheduleReply
from car_finder.analytics import RunUsage
from car_finder.database import Database
from car_finder.schedules import Schedules
from car_finder.service import ConversationService
from car_finder.topics import OUT_OF_SCOPE, is_schedule_followup, is_schedule_request, may_be_car_related


def update(number, text):
    return {"update_id": number, "message": {
        "chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": text,
    }}


def interpretation(action, **kwargs):
    values = {"action": action, "message": "", "frequency": "daily", "local_time": "07:00",
              "timezone_name": None, "criteria": "Zeekr 009 in Lagos"}
    values.update(kwargs)
    return ScheduleReply(ScheduleInterpretation(**values), RunUsage())


class ScopeAgent:
    model = "test"

    def __init__(self, *schedule_answers):
        self.calls = []
        self.schedule_calls = []
        self.schedule_answers = list(schedule_answers)

    async def run(self, chat_id, user_id, text, *, photos=False, session_key=None):
        self.calls.append(text)
        if text == "Explain quantum computing":
            return AgentReply(OUT_OF_SCOPE, "message", 0, [], RunUsage())
        return AgentReply("Which location should I search?", "clarification", 0, [], RunUsage())

    async def interpret_schedule(self, chat_id, user_id, text):
        self.schedule_calls.append(text)
        return self.schedule_answers.pop(0)

    async def reset(self, chat_id, user_id):
        pass


class ContextBlockerTests(unittest.TestCase):
    def test_unfamiliar_models_and_natural_searches_are_not_rejected(self):
        for text in (
            "escalade ext",
            "find me an escalade not older than 2020",
            "Zeekr 009",
            "Find me a Haval Jolion from 2020 or newer",
            "What is the price of a VinFast VF 8?",
            "Do you have a Wuling Mini EV in stock?",
            "I want to rent a Nio ES8",
        ):
            with self.subTest(text=text):
                self.assertTrue(may_be_car_related(text))

    def test_clear_off_topic_requests_still_stop_locally(self):
        for text in ("Tell me a joke", "What is the weather in Lagos?",
                     "What is the price of bitcoin?", "Remind me to drink water every day"):
            with self.subTest(text=text):
                self.assertFalse(may_be_car_related(text, has_car_context=True, awaiting_clarification=True))

    def test_schedule_detection_and_followup_allow_unknown_models(self):
        self.assertTrue(is_schedule_request("Find one Zeekr 009 in Lagos every day at 7am"))
        self.assertTrue(is_schedule_followup("Zeekr 009", has_car_context=False))
        self.assertFalse(is_schedule_followup("What is the weather?", has_car_context=True))


class ContextBlockerServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        database = Database(Path(self.temp.name) / "test.db")
        self.accounts = Accounts(database)
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olusegun")
        self.accounts.save_email(42, "customer@example.com")
        self.schedules = Schedules(database)

    async def test_examples_reach_the_agent_before_and_after_new(self):
        agent = ScopeAgent()
        service = ConversationService(agent, accounts=self.accounts, schedules=self.schedules)
        _, first = await service.respond(update(1, "escalade ext"))
        self.assertIn("location", first.text)
        self.assertTrue(self.accounts.get(42).awaiting_clarification)
        self.assertIn("cleared", (await service.respond(update(2, "/new")))[1])
        self.assertFalse(self.accounts.get(42).has_car_context)
        _, second = await service.respond(update(3, "find me an escalade not older than 2020"))
        self.assertIn("location", second.text)
        self.assertEqual(agent.calls, ["escalade ext", "find me an escalade not older than 2020"])
        self.assertEqual(self.accounts.used_today(42), 0)

    async def test_unknown_models_and_price_questions_reach_the_agent(self):
        agent = ScopeAgent()
        service = ConversationService(agent, accounts=self.accounts, schedules=self.schedules)
        await service.respond(update(10, "Zeekr 009"))
        await service.respond(update(11, "/new"))
        await service.respond(update(12, "What is the price of a VinFast VF 8?"))
        self.assertEqual(agent.calls, ["Zeekr 009", "What is the price of a VinFast VF 8?"])

    async def test_ambiguous_unrelated_question_does_not_create_car_context(self):
        agent = ScopeAgent()
        service = ConversationService(agent, accounts=self.accounts, schedules=self.schedules)
        _, response = await service.respond(update(4, "Explain quantum computing"))
        self.assertIn(OUT_OF_SCOPE, response.text)
        self.assertFalse(self.accounts.get(42).has_car_context)
        self.accounts.set_context(42, has_car_context=True, awaiting_clarification=True)
        await service.respond(update(5, "Explain quantum computing"))
        self.assertTrue(self.accounts.get(42).awaiting_clarification)
        self.assertEqual(self.accounts.used_today(42), 0)

    async def test_unfamiliar_direct_schedule_is_validated_before_creation(self):
        self.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=30))
        agent = ScopeAgent(
            interpretation("create", local_time="14:00", timezone_name="Europe/London"),
            interpretation("out_of_scope", criteria=None),
        )
        service = ConversationService(agent, accounts=self.accounts, schedules=self.schedules)
        _, response = await service.respond(update(6, "/schedule 10:00 | Zeekr 009 in Lagos"))
        self.assertIn("10:00 Africa/Lagos", response)
        schedule = self.schedules.list_for_user(42)[0]
        self.assertEqual((schedule["local_time"], schedule["timezone_name"], schedule["criteria"]),
                         ("10:00", "Africa/Lagos", "Zeekr 009 in Lagos"))
        _, response = await service.respond(update(7, "/schedule 07:00 | Explain quantum computing"))
        self.assertIn(OUT_OF_SCOPE, response)
        self.assertEqual(len(self.schedules.list_for_user(42)), 1)
        self.assertEqual(len(agent.schedule_calls), 2)
        _, response = await service.respond(update(13, "/schedule 25:00 | Zeekr 009"))
        self.assertIn("24-hour time", response)
        self.assertEqual(len(agent.schedule_calls), 2)

    async def test_unknown_model_answers_pending_schedule_question(self):
        self.accounts.set_plan(42, "tier2_monthly", datetime.now(timezone.utc) + timedelta(days=30))
        agent = ScopeAgent(
            interpretation("clarification", message="Which car?", criteria=None),
            interpretation("create"),
        )
        service = ConversationService(agent, accounts=self.accounts, schedules=self.schedules)
        _, response = await service.respond(update(8, "Schedule my search every day at 7am"))
        self.assertIn("Which car?", response)
        self.assertFalse(self.accounts.get(42).has_car_context)
        _, response = await service.respond(update(9, "Zeekr 009"))
        self.assertIn("07:00 Africa/Lagos", response)
        self.assertEqual(self.schedules.list_for_user(42)[0]["criteria"], "Zeekr 009 in Lagos")
        self.assertEqual(len(agent.schedule_calls), 2)

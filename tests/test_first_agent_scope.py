from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from car_finder.accounts import Accounts
from car_finder.agent import CarFinderAgent, SearchAnswer
from car_finder.analytics import Analytics
from car_finder.database import Database
from car_finder.search_flow import SearchInterpretation
from car_finder.search_preferences import SearchContext
from car_finder.service import ConversationService
from car_finder.topics import OUT_OF_SCOPE
from test_market_search import ScriptedModel, candidate, market


def update(number, text, *, channel="telegram"):
    return {"update_id": number, "_channel": channel, "message": {
        "chat": {"id": 42, "type": "private"}, "from": {"id": 42}, "text": text,
    }}


def interpreted(intent, *, make=None, model=None, place=None, latest=False):
    return SearchInterpretation(intent=intent, make=make, model=model, market=place,
                                location_in_latest_message=latest, site_action="unspecified", sites=[])


class FirstAgentScopeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "test.db")
        self.accounts = Accounts(self.db)
        self.accounts.get_or_create(42, 42)
        self.accounts.save_name(42, "Olusegun Akintayo")
        self.accounts.save_email(42, "customer@example.com")
        self.finder = CarFinderAgent(self.db.target, "test", database=self.db)
        self.finder.agent.model = ScriptedModel([])
        self.finder.conversation_agent.model = ScriptedModel([])
        self.service = ConversationService(self.finder, accounts=self.accounts, analytics=Analytics(self.db))

    async def test_unrelated_number_is_rejected_by_first_agent_without_search(self):
        self.finder.criteria_agent.model = interpreter = ScriptedModel([(interpreted("out_of_scope"), [], [])])
        _, reply = await self.service.respond(update(1, "245789"))

        self.assertIn(OUT_OF_SCOPE, reply.text)
        self.assertNotIn("Where should I search", reply.text)
        self.assertEqual(len(interpreter.inputs), 1)
        self.assertEqual(interpreter.tool_snapshots[0], [])
        self.assertIn("245789", interpreter.instructions[0])
        self.assertEqual(self.accounts.used_today(42), 0)
        self.assertFalse(self.accounts.get(42).has_car_context)
        self.assertEqual(self.finder.preferences.context(42).pending, "")
        with self.db.transaction() as q:
            event = q.execute("SELECT outcome, web_search_calls FROM usage_events WHERE request_id=?",
                              ("telegram:1",)).fetchone()
        self.assertEqual((event["outcome"], event["web_search_calls"]), ("out_of_scope", 0))

    async def test_unexplained_number_classified_as_conversation_does_not_ask_for_location(self):
        self.finder.criteria_agent.model = interpreter = ScriptedModel([(interpreted("conversation"), [], [])])
        _, reply = await self.service.respond(update(2, "245789", channel="website"))

        self.assertIn(OUT_OF_SCOPE, reply.text)
        self.assertEqual(len(interpreter.inputs), 1)
        self.assertEqual(self.finder.conversation_agent.model.inputs, [])
        self.assertEqual(self.accounts.used_today(42), 0)

    async def test_unexplained_number_after_a_greeting_is_not_treated_as_a_car(self):
        session = self.finder._session(42, 42)
        await session.add_items([{"role": "user", "content": "Hi"},
                                 {"role": "assistant", "content": "Hi! How can I help?"}])
        session.close()
        self.finder.criteria_agent.model = ScriptedModel([(interpreted("conversation"), [], [])])
        _, reply = await self.service.respond(update(3, "245789"))
        self.assertIn(OUT_OF_SCOPE, reply.text)
        self.assertEqual(self.finder.conversation_agent.model.inputs, [])

    async def test_unrelated_messages_are_checked_during_pending_preferences(self):
        for index, pending in enumerate(("location_choice", "sites_choice", "location_default", "sites_default")):
            with self.subTest(pending=pending):
                await self.finder.reset(42, 42)
                context = SearchContext(make="Toyota", model="Camry", pending=pending,
                    market=None if pending == "location_choice" else market().model_dump(),
                    offer_location_default=pending == "location_default",
                    offer_sites_default=pending == "sites_default")
                self.finder.preferences.save_context(42, context)
                self.accounts.set_context(42, has_car_context=True, awaiting_clarification=True)
                self.finder.criteria_agent.model = interpreter = ScriptedModel([(interpreted("out_of_scope"), [], [])])

                _, reply = await self.service.respond(update(10 + index, "245789"))
                self.assertIn(OUT_OF_SCOPE, reply.text)
                self.assertEqual(self.finder.preferences.context(42), context)
                self.assertTrue(self.accounts.get(42).awaiting_clarification)
                self.assertEqual(len(interpreter.inputs), 1)
                self.assertIn(pending, str(interpreter.inputs[0]))

    async def test_numeric_car_model_can_still_start_a_search(self):
        self.finder.criteria_agent.model = ScriptedModel([
            (interpreted("new_search", make="Peugeot", model="3008"), [], []),
        ])
        _, reply = await self.service.respond(update(20, "3008"))
        self.assertIn("Where should I search", reply.text)
        self.assertEqual(self.finder.preferences.context(42).model, "3008")
        self.assertEqual(self.finder.agent.model.inputs, [])

    async def test_numeric_budget_followup_remains_valid(self):
        self.finder.preferences.save_context(42, SearchContext(make="Toyota", model="Camry"))
        self.accounts.set_context(42, has_car_context=True, awaiting_clarification=True)
        session = self.finder._session(42, 42)
        await session.add_items([{"role": "user", "content": "Find a Toyota Camry"},
                                 {"role": "assistant", "content": "What is your budget?"}])
        session.close()
        self.finder.criteria_agent.model = ScriptedModel([
            (interpreted("refine_search", make="Toyota", model="Camry"), [], []),
        ])
        _, reply = await self.service.respond(update(21, "245789"))
        self.assertIn("Where should I search", reply.text)
        self.assertNotIn(OUT_OF_SCOPE, reply.text)
        self.assertEqual(self.finder.preferences.context(42).model, "Camry")

    async def test_saved_location_number_still_works_without_an_ai_call(self):
        self.finder.preferences.add_location(42, market("Lagos, Nigeria", country="NG", city="Lagos"))
        self.finder.preferences.save_context(42, SearchContext(make="Toyota", model="Camry", pending="location_choice"))
        self.accounts.set_context(42, has_car_context=True, awaiting_clarification=True)
        self.finder.criteria_agent.model = interpreter = ScriptedModel([])
        url = "https://market.example/car/1"
        self.finder.agent.model = search = ScriptedModel([
            (SearchAnswer(kind="results", message="", listings=[candidate(url, "Ikeja")]), [url], []),
        ])
        _, reply = await self.service.respond(update(22, "1"))
        self.assertIn(url, reply.text)
        self.assertEqual(interpreter.inputs, [])
        self.assertEqual(len(search.inputs), 1)
        self.assertEqual(self.finder.preferences.context(42).market["country_code"], "NG")

    async def test_car_question_during_location_prompt_does_not_overwrite_search(self):
        context = SearchContext(make="Toyota", model="Camry", pending="location_choice")
        self.finder.preferences.save_context(42, context)
        self.accounts.set_context(42, has_car_context=True, awaiting_clarification=True)
        self.finder.criteria_agent.model = ScriptedModel([(interpreted("conversation"), [], [])])
        self.finder.conversation_agent.model = ScriptedModel([
            (SearchAnswer(kind="message", message="A hybrid uses an engine and an electric motor.", listings=[]), [], []),
        ])
        _, reply = await self.service.respond(update(23, "How does a hybrid work?"))
        self.assertIn("electric motor", reply.text)
        self.assertEqual(self.finder.preferences.context(42), context)

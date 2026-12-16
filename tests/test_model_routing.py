from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from car_finder.accounts import Accounts
from car_finder.agent import CarFinderAgent, SearchAnswer, _CaptureUsage
from car_finder.analytics import Analytics, usage_for_responses
from car_finder.config import AgentModels, Settings
from car_finder.database import Database
from car_finder.model_settings import AgentModelStore
from car_finder.search_flow import SearchInterpretation


ENV = {"TELEGRAM_BOT_TOKEN": "bot", "OPENAI_API_KEY": "key"}


def response(input_tokens=1000, output_tokens=100, *, search=False):
    usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens,
                            input_tokens_details=SimpleNamespace(cached_tokens=0, cache_write_tokens=0))
    web = SimpleNamespace(type="web_search_call", status="completed", action=SimpleNamespace(type="search"))
    return SimpleNamespace(usage=usage, output=[web] if search else [])


class ModelRoutingTests(unittest.TestCase):
    def test_defaults_assign_models_and_tools_by_role(self):
        settings = Settings.from_env(ENV)
        models = settings.agent_models
        self.assertEqual(models, AgentModels())
        with TemporaryDirectory() as directory:
            finder = CarFinderAgent(str(Path(directory) / "test.db"), settings.model, models=models)
            self.assertEqual(finder.criteria_agent.model, models.criteria)
            self.assertEqual(finder.conversation_agent.model, models.conversation)
            self.assertEqual(finder.agent.model, models.search)
            self.assertNotIn("location", finder._agent_snapshot())
            self.assertEqual(finder.schedule_agent.model, models.schedule)
            for agent in (finder.criteria_agent, finder.conversation_agent, finder.schedule_agent):
                self.assertFalse(agent.tools)
            for agent in (finder.agent,):
                self.assertTrue(any(type(tool).__name__ == "WebSearchTool" for tool in agent.tools))
                self.assertEqual(agent.tools[0].search_content_types, ["text"])
                self.assertEqual(agent.model_settings.tool_choice, "required")

    def test_legacy_model_and_role_overrides_are_respected(self):
        env = {**ENV, "OPENAI_MODEL": "legacy-custom-model", "OPENAI_SEARCH_MODEL": "gpt-6.2-sol",
               "OPENAI_SCHEDULE_MODEL": "gpt-6-luna"}
        settings = Settings.from_env(env)
        self.assertEqual(settings.agent_models.search, "gpt-6.2-sol")
        self.assertEqual(settings.agent_models.schedule, "gpt-6-luna")
        self.assertEqual(settings.agent_models.criteria, "legacy-custom-model")
        self.assertEqual(settings.model, "gpt-6.2-sol")
        with TemporaryDirectory() as directory:
            legacy = CarFinderAgent(str(Path(directory) / "test.db"), "custom-model")
            self.assertEqual(legacy.schedule_agent.model, "custom-model")

    def test_former_astra_default_upgrades_to_cheaper_defaults(self):
        settings = Settings.from_env({**ENV, "OPENAI_MODEL": "gpt-6.2-astra"})
        self.assertEqual(settings.agent_models, AgentModels())
        selected = Settings.from_env({**ENV, "OPENAI_MODEL": "gpt-6.2-astra",
                                      "OPENAI_SEARCH_MODEL": "gpt-6.2-astra"})
        self.assertEqual(selected.agent_models.search, "gpt-6.2-astra")
        self.assertEqual(selected.agent_models.schedule, "gpt-6-luna")

    def test_empty_model_configuration_is_rejected(self):
        for key in ("OPENAI_MODEL", "OPENAI_CRITERIA_MODEL", "OPENAI_SEARCH_MODEL"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                Settings.from_env({**ENV, key: "  "})

    def test_retired_location_and_turn_settings_do_not_break_startup(self):
        settings = Settings.from_env({**ENV, "OPENAI_LOCATION_MODEL": " ",
                                      "CAR_FINDER_MAX_AGENT_TURNS": "obsolete"})
        self.assertEqual(settings.agent_models, AgentModels())

    def test_standard_rates_and_long_context_pricing(self):
        self.assertEqual(usage_for_responses("gpt-6-luna", [response(search=True)]).estimated_usd,
                         Decimal("0.01015"))
        self.assertEqual(usage_for_responses("gpt-6.2-sol", [response(search=True)]).estimated_usd,
                         Decimal("0.013"))
        self.assertEqual(usage_for_responses("gpt-6.1-terra", [response(search=True)]).estimated_usd,
                         Decimal("0.0115"))
        self.assertEqual(usage_for_responses("gpt-6.2-astra", [response(search=True)]).estimated_usd,
                         Decimal("0.022"))
        self.assertEqual(usage_for_responses("gpt-6-luna", [response(273_000, 100)]).estimated_usd,
                         Decimal("0.054675"))

    def test_missing_usage_in_one_response_marks_the_whole_component_unpriced(self):
        measured = usage_for_responses("gpt-6.2-sol", [response(), SimpleNamespace(usage=None, output=[])])
        self.assertEqual((measured.input_tokens, measured.output_tokens), (1000, 100))
        self.assertIsNone(measured.estimated_usd)

    def test_reported_cache_reads_and_writes_use_their_own_rates(self):
        sample = response(search=True)
        sample.usage.input_tokens_details = SimpleNamespace(cached_tokens=200, cache_write_tokens=300)
        measured = usage_for_responses("gpt-6.1-terra", [sample])
        self.assertEqual((measured.cached_input_tokens, measured.cache_write_tokens), (200, 300))
        self.assertEqual(measured.estimated_usd, Decimal("0.011385"))

    def test_saved_models_are_shared_persistent_and_validated_as_one_update(self):
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "models.db")
            admin_store = AgentModelStore(db)
            worker_store = AgentModelStore(db)
            with db.transaction(write=True) as q:
                q.execute("INSERT INTO agent_model_settings(role, model, updated_at) VALUES (?, ?, ?)",
                          ("photo_search", "legacy-model", "2026-01-01"))
                q.execute("INSERT INTO agent_model_settings(role, model, updated_at) VALUES (?, ?, ?)",
                          ("location", "legacy-model", "2026-01-01"))
            described = admin_store.describe(AgentModels())
            self.assertNotIn("photo_search", described["models"])
            self.assertNotIn("photo_search", [role["id"] for role in described["roles"]])
            self.assertNotIn("location", described["models"])
            self.assertNotIn("location", [role["id"] for role in described["roles"]])
            admin_store.save({"search": "gpt-6-luna", "schedule": "gpt-6.2-astra"})
            worker = worker_store.resolve(AgentModels())
            self.assertEqual((worker.search, worker.schedule), ("gpt-6-luna", "gpt-6.2-astra"))
            with self.assertRaises(ValueError):
                admin_store.save({"search": "gpt-6.2-sol", "schedule": "not-a-model"})
            self.assertEqual(worker_store.resolve(AgentModels()).search, "gpt-6-luna")
            with self.assertRaises(ValueError):
                admin_store.save({"not-a-role": "gpt-6-luna"})

    def test_new_snapshots_apply_admin_choice_without_mutating_inflight_agents(self):
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "models.db")
            store = AgentModelStore(db)
            finder = CarFinderAgent(db.target, "legacy", database=db, models=AgentModels(), model_store=store)
            before = finder._agent_snapshot()
            store.save({"search": "gpt-6-luna", "schedule": "gpt-6.1-terra"})
            after = finder._agent_snapshot()
            self.assertEqual(before["search"].model, "gpt-6.1-terra")
            self.assertEqual(after["search"].model, "gpt-6-luna")
            self.assertNotIn("location", after)
            self.assertEqual(after["schedule"].model, "gpt-6.1-terra")
            self.assertEqual(before["search"].model, "gpt-6.1-terra")
            self.assertTrue(after["search"].tools)


class UsageByModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_inflight_search_keeps_snapshot_and_next_request_uses_new_model(self):
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "models.db")
            store = AgentModelStore(db)
            finder = CarFinderAgent(db.target, "legacy", database=db, models=AgentModels(), model_store=store)
            observed = []
            interpretation = SearchInterpretation(intent="conversation", make=None, model=None, market=None,
                location_in_latest_message=False, site_action="unspecified", sites=[])
            conversation = SearchAnswer(kind="message", message="A helpful car answer.", listings=[])

            async def fake_run(agent, input, **kwargs):
                observed.append((agent.name, agent.model))
                provider_response = response()
                await kwargs["hooks"].on_llm_end(None, agent, provider_response)
                if agent.name == "Car Finder search interpreter":
                    store.save({"conversation": "gpt-6.2-astra"})
                    result = interpretation
                else:
                    result = conversation
                return SimpleNamespace(final_output=result, raw_responses=[provider_response])

            with patch("car_finder.agent.Runner.run", new=fake_run):
                first = await finder.run(1, 1, "How does a hybrid work?")
                second = await finder.run(1, 1, "How does regeneration work?")
            self.assertEqual(first.text, "A helpful car answer.")
            self.assertEqual(observed[1][1], "gpt-6-luna")
            self.assertEqual(observed[3][1], "gpt-6.2-astra")
            self.assertEqual({item.model for item in second.usage.components}, {"gpt-6-luna", "gpt-6.2-astra"})

    async def test_swallowed_failed_retry_makes_cost_uncertain(self):
        capture = _CaptureUsage()
        search = SimpleNamespace(name="Search", model="gpt-6.2-sol")
        await capture.on_llm_end(None, search, response(search=True))
        capture.note_failure(search)
        usage = capture.usage()
        self.assertEqual((usage.input_tokens, usage.web_search_calls), (1000, 1))
        self.assertIsNone(usage.estimated_usd)
        self.assertIsNone(usage.components[0].usage.estimated_usd)

    async def test_unknown_model_keeps_known_components_but_marks_request_unpriced(self):
        capture = _CaptureUsage()
        await capture.on_llm_end(None, SimpleNamespace(name="Criteria", model="gpt-6-luna"), response())
        await capture.on_llm_end(None, SimpleNamespace(name="Search", model="custom-model"), response(search=True))
        usage = capture.usage()
        self.assertEqual((usage.input_tokens, usage.output_tokens, usage.web_search_calls), (2000, 200, 1))
        self.assertIsNone(usage.estimated_usd)
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "usage.db")
            Accounts(db)
            analytics = Analytics(db)
            analytics.record(1, "request", "unused", "results", usage)
            report = analytics.report()
            self.assertEqual((report["runs"], report["result_sets"], report["unpriced_runs"]), (1, 1, 1))
            breakdown = {row["agent"]: row for row in analytics.agent_breakdown()}
            self.assertEqual(Decimal(breakdown["Criteria"]["estimated_usd"]), Decimal("0.00015"))
            self.assertEqual(breakdown["Search"]["unpriced_components"], 1)

    async def test_failed_request_components_are_not_reported_as_priced(self):
        capture = _CaptureUsage()
        await capture.on_llm_end(None, SimpleNamespace(name="Criteria", model="gpt-6-luna"), response())
        with TemporaryDirectory() as directory:
            db = Database(Path(directory) / "usage.db")
            Accounts(db)
            analytics = Analytics(db)
            analytics.record(1, "request", "unused", "error", capture.usage())
            self.assertEqual(analytics.report()["unpriced_runs"], 1)
            self.assertEqual(analytics.agent_breakdown()[0]["unpriced_components"], 1)


if __name__ == "__main__":
    unittest.main()

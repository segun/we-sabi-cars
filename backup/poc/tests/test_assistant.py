import json
import unittest
from types import SimpleNamespace

from car_finder.assistant import criteria_from_query


class FakeResponses:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return next(self.responses)


class AssistantTests(unittest.TestCase):
    def test_asks_for_missing_criteria_and_returns_shared_model(self):
        question = SimpleNamespace(
            id="response-1", output=[], output_text="What is the maximum mileage?"
        )
        call = SimpleNamespace(
            type="function_call", name="set_search_criteria", arguments=json.dumps({
                "make": "Toyota", "model": "Camry", "min_year": 2018,
                "max_year": 2022, "max_price_ngn": 15_000_000,
                "max_mileage_km": 80_000, "min_price_ngn": None,
                "condition": None, "transmission": "automatic", "model_aliases": [],
            }),
        )
        answer = SimpleNamespace(id="response-2", output=[call], output_text="")
        client = SimpleNamespace(responses=FakeResponses([question, answer]))
        questions = []

        criteria = criteria_from_query(
            "Find an automatic Toyota Camry", client=client,
            input_fn=lambda _: "80000 km", output_fn=questions.append,
        )

        self.assertEqual(questions, ["What is the maximum mileage?"])
        self.assertEqual(criteria.make, "Toyota")
        self.assertEqual(criteria.max_mileage_km, 80_000)
        self.assertEqual(criteria.transmission, "automatic")
        self.assertEqual(client.responses.calls[1]["previous_response_id"], "response-1")


if __name__ == "__main__":
    unittest.main()

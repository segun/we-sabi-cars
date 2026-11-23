"""Turn a user's description into the same criteria used by direct searches."""

from collections.abc import Callable

from openai import OpenAI

from car_finder.models import SearchCriteria
from car_finder.validation import criteria_from_arguments

DEFAULT_ASSISTANT_MODEL = "gpt-4.1-mini"

_PROPERTIES = {
    "make": {"type": "string"},
    "model": {"type": "string"},
    "min_year": {"type": "integer"},
    "max_year": {"type": "integer"},
    "max_price_ngn": {"type": "integer"},
    "max_mileage_km": {"type": "integer"},
    "min_price_ngn": {"type": ["integer", "null"]},
    "condition": {"type": ["string", "null"]},
    "transmission": {"type": ["string", "null"]},
    "model_aliases": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Full alternative model names explicitly accepted by the user.",
    },
}
_SEARCH_TOOL = {
    "type": "function",
    "name": "set_search_criteria",
    "description": "Set the car search criteria supplied by the user.",
    "parameters": {
        "type": "object",
        "properties": _PROPERTIES,
        "required": list(_PROPERTIES),
        "additionalProperties": False,
    },
    "strict": True,
}
_INSTRUCTIONS = (
    "Extract the user's car search criteria. Ask for missing make, model, "
    "minimum and maximum year, maximum price in naira, or maximum mileage "
    "in kilometres rather than guessing. The minimum price, condition, "
    "transmission and alternative model names are optional: use null or "
    "an empty array if not supplied. Do not invent alternatives."
)


def criteria_from_query(
    query: str,
    client: OpenAI | None = None,
    model: str = DEFAULT_ASSISTANT_MODEL,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> SearchCriteria:
    if not query.strip():
        raise ValueError("A search description is required")
    if client is None:
        client = OpenAI(timeout=60.0)

    previous_response_id = None
    message = query
    for clarification_count in range(4):
        request = {
            "model": model,
            "input": message,
            "instructions": _INSTRUCTIONS,
            "tools": [_SEARCH_TOOL],
        }
        if previous_response_id is not None:
            request["previous_response_id"] = previous_response_id
        response = client.responses.create(**request)
        for item in response.output:
            if item.type == "function_call" and item.name == "set_search_criteria":
                return criteria_from_arguments(item.arguments)

        if not response.output_text:
            raise ValueError("The assistant did not provide search criteria or a question")
        if clarification_count == 3:
            raise ValueError("Too many clarification questions")
        output_fn(response.output_text)
        message = input_fn("Your answer: ")
        previous_response_id = response.id

    raise ValueError("Could not determine search criteria")

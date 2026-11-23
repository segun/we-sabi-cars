import json

from car_finder.models import SearchCriteria


def criteria_from_arguments(arguments_json: str) -> SearchCriteria:
    arguments = json.loads(arguments_json)
    if not isinstance(arguments, dict):
        raise ValueError("Search criteria must be a JSON object")
    try:
        return SearchCriteria(**arguments)
    except TypeError as exc:
        raise ValueError(f"Invalid search criteria: {exc}") from exc

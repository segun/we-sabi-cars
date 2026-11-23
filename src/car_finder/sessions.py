"""Persist replayable agent history without output-only web image metadata."""

from agents import SQLiteSession


def replayable(items: list[dict]) -> list[dict]:
    result = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "web_search_call" and "results" in item:
            item = {key: value for key, value in item.items() if key != "results"}
        result.append(item)
    return result


class CarFinderSQLiteSession(SQLiteSession):
    async def add_items(self, items: list[dict]) -> None:
        await super().add_items(replayable(items))

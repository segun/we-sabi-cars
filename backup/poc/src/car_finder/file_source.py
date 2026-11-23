import json
from pathlib import Path

from car_finder.models import CarListing


def load_listings(path: str | Path) -> list[CarListing]:
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("The listings file must contain a JSON array of objects")
    return [CarListing.from_mapping(row) for row in rows]

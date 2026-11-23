from dataclasses import dataclass
from enum import Enum
import re

from car_finder.models import CarListing, SearchCriteria


class MatchStatus(str, Enum):
    MATCH = "match"
    NEEDS_VERIFICATION = "needs verification"
    REJECTED = "rejected"


@dataclass(frozen=True)
class MatchAssessment:
    listing: CarListing
    status: MatchStatus
    missing_fields: tuple[str, ...] = ()
    failed_fields: tuple[str, ...] = ()


def _text(value: str) -> str:
    return " ".join(value.casefold().split())


def _name(value: str) -> str:
    """Ignore spacing and punctuation without accepting different model variants."""
    return "".join(character for character in value.casefold() if character.isalnum())


def _same_model_family(actual: str, expected: str) -> bool:
    """A family-only name, such as GLE-Class, cannot establish a GLE 450 trim."""
    actual_parts = re.findall(r"[^\W\d_]+|\d+", actual.casefold())
    expected_parts = re.findall(r"[^\W\d_]+|\d+", expected.casefold())
    return bool(
        actual_parts and expected_parts
        and actual_parts[0] == expected_parts[0]
        and not any(part.isdigit() for part in actual_parts)
        and any(part.isdigit() for part in expected_parts)
    )


def assess_listing(car: CarListing, criteria: SearchCriteria) -> MatchAssessment:
    """Evaluate all sources using the same criteria and missing-data rules."""
    model_names = (criteria.model, *criteria.model_aliases)
    allowed_models = {_name(name) for name in model_names}
    checks = {
        "make": lambda v: isinstance(v, str) and _name(v) == _name(criteria.make),
        "year": lambda v: type(v) is int and criteria.min_year <= v <= criteria.max_year,
        "price_ngn": lambda v: (
            type(v) is int
            and 0 < v <= criteria.max_price_ngn
            and (criteria.min_price_ngn is None or v >= criteria.min_price_ngn)
        ),
        "mileage_km": lambda v: type(v) is int and 0 <= v <= criteria.max_mileage_km,
    }
    if criteria.condition is not None:
        checks["condition"] = lambda v: (
            isinstance(v, str) and _text(v) == _text(criteria.condition)
        )
    if criteria.transmission is not None:
        checks["transmission"] = lambda v: (
            isinstance(v, str) and _text(v) == _text(criteria.transmission)
        )

    missing, failed = [], []
    model_values = [value for value in (car.model, car.trim) if value is not None and value != ""]
    if not model_values or all(isinstance(value, str) and not value.strip() for value in model_values):
        missing.append("model")
    elif any(isinstance(value, str) and _name(value) in allowed_models for value in model_values):
        pass
    elif (
        isinstance(car.model, str)
        and (car.trim is None or (isinstance(car.trim, str) and not car.trim.strip()))
        and any(_same_model_family(car.model, expected) for expected in model_names)
    ):
        missing.append("model")
    else:
        failed.append("model")

    for field, check in checks.items():
        value = getattr(car, field)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(field)
        elif not check(value):
            failed.append(field)

    if car.source_cited is False:
        missing.append("source citation")

    status = (
        MatchStatus.REJECTED if failed
        else MatchStatus.NEEDS_VERIFICATION if missing
        else MatchStatus.MATCH
    )
    return MatchAssessment(car, status, tuple(missing), tuple(failed))


def matches(car: CarListing, criteria: SearchCriteria) -> bool:
    return assess_listing(car, criteria).status is MatchStatus.MATCH

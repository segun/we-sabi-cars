from collections.abc import Iterable

from car_finder.matching import MatchAssessment, MatchStatus, assess_listing
from car_finder.models import CarListing, SearchCriteria


def assess_listings(
    criteria: SearchCriteria, listings: Iterable[CarListing]
) -> list[MatchAssessment]:
    return [assess_listing(car, criteria) for car in listings]


def search_listings(
    criteria: SearchCriteria, listings: Iterable[CarListing]
) -> list[CarListing]:
    return [
        result.listing
        for result in assess_listings(criteria, listings)
        if result.status is MatchStatus.MATCH
    ]


def rank_listings(listings: Iterable[CarListing]) -> list[CarListing]:
    """Balance lower price, newer year and lower mileage across the results."""
    cars = list(listings)
    if not cars:
        return []
    if any(
        type(car.price_ngn) is not int
        or type(car.year) is not int
        or type(car.mileage_km) is not int
        for car in cars
    ):
        raise ValueError("Ranked listings must have a confirmed price, year, and mileage")

    min_price, max_price = min(c.price_ngn for c in cars), max(c.price_ngn for c in cars)
    min_year, max_year = min(c.year for c in cars), max(c.year for c in cars)
    min_mileage, max_mileage = min(c.mileage_km for c in cars), max(c.mileage_km for c in cars)

    def fraction(value: int, lower: int, upper: int) -> float:
        return (value - lower) / (upper - lower) if upper != lower else 0.0

    def rank(car: CarListing) -> tuple[float, int, int, int]:
        score = (
            fraction(car.price_ngn, min_price, max_price)
            + fraction(max_year - car.year, 0, max_year - min_year)
            + fraction(car.mileage_km, min_mileage, max_mileage)
        )
        return score, car.price_ngn, -car.year, car.mileage_km

    return sorted(cars, key=rank)

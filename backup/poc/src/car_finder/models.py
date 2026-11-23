from dataclasses import dataclass
from typing import Mapping


@dataclass
class CarListing:
    """A listing from any source; unknown details are represented by None."""

    make: str | None
    model: str | None
    year: int | None
    price_ngn: int | None
    mileage_km: int | None
    source_url: str = ""
    condition: str | None = None
    transmission: str | None = None
    trim: str | None = None
    # None means the source does not provide citation metadata (e.g. a local file).
    source_cited: bool | None = None

    @classmethod
    def from_mapping(cls, row: Mapping[str, object]) -> "CarListing":
        """Convert external JSON into the shared model at the source boundary."""
        url = row.get("source_url") or row.get("url") or ""
        return cls(
            make=row.get("make"),
            model=row.get("model"),
            year=row.get("year"),
            price_ngn=row.get("price_ngn"),
            mileage_km=row.get("mileage_km"),
            source_url=url if isinstance(url, str) else "",
            condition=row.get("condition"),
            transmission=row.get("transmission"),
            trim=row.get("trim"),
        )


@dataclass
class SearchCriteria:
    make: str
    model: str
    min_year: int
    max_year: int
    max_price_ngn: int
    max_mileage_km: int
    min_price_ngn: int | None = None
    condition: str | None = None
    transmission: str | None = None
    model_aliases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for field in ("make", "model"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field} must be a non-empty string")

        for field in ("min_year", "max_year", "max_price_ngn", "max_mileage_km"):
            if type(getattr(self, field)) is not int:
                raise ValueError(f"{field} must be an integer")

        if self.min_year <= 0 or self.max_year <= 0:
            raise ValueError("Years must be greater than zero")
        if self.min_year > self.max_year:
            raise ValueError("Minimum year cannot be greater than maximum year")
        if self.max_price_ngn <= 0:
            raise ValueError("Maximum price must be greater than zero")
        if self.max_mileage_km < 0:
            raise ValueError("Maximum mileage cannot be negative")
        if self.min_price_ngn is not None:
            if type(self.min_price_ngn) is not int or self.min_price_ngn < 0:
                raise ValueError("Minimum price must be a non-negative integer")
            if self.min_price_ngn > self.max_price_ngn:
                raise ValueError("Minimum price cannot be greater than maximum price")

        for field in ("condition", "transmission"):
            value = getattr(self, field)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{field} must be a non-empty string when specified")

        if self.model_aliases is None:
            self.model_aliases = ()
        if not isinstance(self.model_aliases, (list, tuple)) or any(
            not isinstance(alias, str) or not alias.strip() for alias in self.model_aliases
        ):
            raise ValueError("model_aliases must be a list of non-empty strings")
        self.model_aliases = tuple(self.model_aliases)

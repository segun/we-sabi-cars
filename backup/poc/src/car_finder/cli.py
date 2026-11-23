import argparse
import sys
from collections import Counter
from collections.abc import Sequence

from openai import OpenAIError

from car_finder.assistant import DEFAULT_ASSISTANT_MODEL, criteria_from_query
from car_finder.file_source import load_listings
from car_finder.live_search import DEFAULT_DOMAINS, DEFAULT_SEARCH_MODEL, search_live_listings
from car_finder.matching import MatchAssessment, MatchStatus
from car_finder.models import SearchCriteria
from car_finder.search import assess_listings, rank_listings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Find cars using live websites or a local JSON file."
    )
    parser.add_argument("--source", choices=("live", "file"), default="live")
    parser.add_argument("--file", default="data/listings.json", help="JSON file for --source file")
    parser.add_argument("--domain", action="append", help="Live-search domain; may be repeated")
    parser.add_argument("--query", help="Describe your search in natural language")
    parser.add_argument("--make")
    parser.add_argument("--model", help="Car model")
    parser.add_argument(
        "--model-alias", action="append", help="Another acceptable model name; may be repeated"
    )
    parser.add_argument("--min-year", type=int)
    parser.add_argument("--max-year", type=int)
    parser.add_argument("--min-price-ngn", type=int)
    parser.add_argument("--max-price-ngn", type=int)
    parser.add_argument("--max-mileage-km", type=int)
    parser.add_argument("--condition")
    parser.add_argument("--transmission")
    parser.add_argument(
        "--limit", type=int, default=5, help="Maximum number of confirmed matches to display"
    )
    parser.add_argument(
        "--search-model", default=DEFAULT_SEARCH_MODEL, help="OpenAI model for live search"
    )
    parser.add_argument(
        "--assistant-model", default=DEFAULT_ASSISTANT_MODEL,
        help="OpenAI model for natural-language criteria",
    )
    return parser


def _criteria(args: argparse.Namespace, parser: argparse.ArgumentParser) -> SearchCriteria:
    names = (
        "make", "model", "min_year", "max_year", "max_price_ngn", "max_mileage_km",
        "min_price_ngn", "condition", "transmission", "model_alias",
    )
    supplied = any(getattr(args, name) is not None for name in names)
    if args.query is not None and supplied:
        parser.error("Use either --query or individual criteria, not both")
    if args.query is not None or not supplied:
        query = args.query
        if query is None:
            query = input("Describe the car you are looking for: ")
        return criteria_from_query(query, model=args.assistant_model)

    required = ("make", "model", "min_year", "max_year", "max_price_ngn", "max_mileage_km")
    missing = ["--" + name.replace("_", "-") for name in required if getattr(args, name) is None]
    if missing:
        parser.error("Missing required criteria: " + ", ".join(missing))
    return SearchCriteria(
        make=args.make,
        model=args.model,
        min_year=args.min_year,
        max_year=args.max_year,
        max_price_ngn=args.max_price_ngn,
        max_mileage_km=args.max_mileage_km,
        min_price_ngn=args.min_price_ngn,
        condition=args.condition,
        transmission=args.transmission,
        model_aliases=tuple(args.model_alias or ()),
    )


def _print_results(assessments: list[MatchAssessment], limit: int) -> None:
    matches = rank_listings(
        item.listing for item in assessments if item.status is MatchStatus.MATCH
    )
    pending = [item for item in assessments if item.status is MatchStatus.NEEDS_VERIFICATION]

    print("\nMatches (ranked by price, year, and mileage)")
    if not matches:
        print("No matches with all required details confirmed.")
        rejected = Counter(
            field for item in assessments if item.status is MatchStatus.REJECTED
            for field in item.failed_fields
        )
        if rejected:
            print("Excluded by filters: " + ", ".join(
                f"{field} ({count})" for field, count in rejected.most_common()
            ))
    for car in matches[:limit]:
        model = car.model
        if car.trim and car.trim.casefold() != (car.model or "").casefold():
            if car.model and car.model.casefold() in car.trim.casefold():
                model = car.trim
            elif not car.model or car.trim.casefold() not in car.model.casefold():
                model = f"{car.model or ''} {car.trim}".strip()
        details = [
            f"{car.year} {car.make} {model}",
            f"₦{car.price_ngn:,}",
            f"{car.mileage_km:,} km",
        ]
        if isinstance(car.condition, str) and car.condition.strip():
            details.append(car.condition)
        if isinstance(car.transmission, str) and car.transmission.strip():
            details.append(car.transmission)
        if car.source_url:
            details.append(car.source_url)
        print(" | ".join(details))

    if pending:
        print("\nNeeds verification")
        for item in pending:
            car = item.listing
            name = " ".join(
                str(part) for part in (car.year, car.make, car.model) if part is not None
            )
            location = car.source_url or name or "Listing without a URL"
            print(f"{location} — unconfirmed: {', '.join(item.missing_fields)}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.limit <= 0:
        parser.error("--limit must be greater than zero")
    if args.source == "file" and args.domain:
        parser.error("--domain can only be used with --source live")

    try:
        criteria = _criteria(args, parser)
        if args.source == "file":
            listings = load_listings(args.file)
            print(f"Source: {args.file} (local file)")
        else:
            result = search_live_listings(
                criteria,
                domains=tuple(args.domain or DEFAULT_DOMAINS),
                model=args.search_model,
            )
            for domain, error in result.failed_sites.items():
                print(f"Could not search {domain}: {error}", file=sys.stderr)
            if not result.completed_sites:
                print("No live sites were searched successfully.", file=sys.stderr)
                return 1
            listings = result.listings
            print("Searched: " + ", ".join(result.completed_sites))
            for domain, stats in result.site_stats.items():
                detail = f"{domain}: {stats.returned} returned, {stats.sourced} with source evidence"
                if stats.uncited:
                    detail += f", {stats.uncited} needing citation verification"
                if stats.missing_source:
                    detail += f", {stats.missing_source} omitted without source evidence"
                if stats.invalid:
                    detail += f", {stats.invalid} invalid"
                print(detail)
        _print_results(assess_listings(criteria, listings), args.limit)
    except (ValueError, OSError, OpenAIError, EOFError) as exc:
        print(f"Search failed: {exc}", file=sys.stderr)
        return 1
    return 0

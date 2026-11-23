import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from car_finder.cli import main
from car_finder.live_search import LiveSearchResult, SiteSearchStats
from car_finder.models import CarListing, SearchCriteria


class CLITests(unittest.TestCase):
    def test_file_search_does_not_use_openai_and_shows_missing_details(self):
        rows = [
            {"make": "Toyota", "model": "Camry", "year": 2020, "price_ngn": 12_000_000,
             "mileage_km": 60_000, "transmission": 123},
            {"make": "Toyota", "model": "Camry", "year": 2021, "price_ngn": None,
             "mileage_km": 40_000},
        ]
        stdout = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cars.json"
            path.write_text(json.dumps(rows), encoding="utf-8")
            with patch("car_finder.cli.criteria_from_query") as assistant, \
                    patch("car_finder.cli.search_live_listings") as live_search, \
                    contextlib.redirect_stdout(stdout):
                status = main([
                    "--source", "file", "--file", str(path), "--make", "Toyota", "--model", "Camry",
                    "--min-year", "2018", "--max-year", "2022", "--max-price-ngn", "15000000",
                    "--max-mileage-km", "80000",
                ])
        self.assertEqual(status, 0)
        assistant.assert_not_called()
        live_search.assert_not_called()
        self.assertIn("2020 Toyota Camry", stdout.getvalue())
        self.assertIn("2021 Toyota Camry — unconfirmed: price_ngn", stdout.getvalue())

    def test_natural_language_criteria_are_used_by_live_search(self):
        criteria = SearchCriteria("Honda", "Civic", 2018, 2022, 15_000_000, 80_000)
        result = LiveSearchResult(
            listings=[CarListing("Honda", "Civic", 2020, 12_000_000, 60_000)],
            completed_sites=["jiji.ng"],
        )
        with patch("car_finder.cli.criteria_from_query", return_value=criteria) as assistant, \
                patch("car_finder.cli.search_live_listings", return_value=result) as live_search, \
                contextlib.redirect_stdout(io.StringIO()):
            status = main(["--query", "Find me a Honda Civic"])
        self.assertEqual(status, 0)
        assistant.assert_called_once_with("Find me a Honda Civic", model="gpt-4.1-mini")
        self.assertIs(live_search.call_args.args[0], criteria)

    def test_live_search_uses_the_same_matcher_and_reports_partial_failures(self):
        result = LiveSearchResult(
            listings=[
                CarListing("Toyota", "Camry", 2020, 12_000_000, 60_000, "https://jiji.ng/a"),
                CarListing("Toyota", "Camry", 2021, 11_000_000, None, "https://jiji.ng/b"),
                CarListing("Honda", "Accord", 2020, 10_000_000, 50_000, "https://jiji.ng/c"),
            ],
            completed_sites=["jiji.ng"], failed_sites={"cars.ng": "unavailable"},
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("car_finder.cli.search_live_listings", return_value=result) as search, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            status = main([
                "--make", "Toyota", "--model", "Camry", "--min-year", "2018",
                "--max-year", "2022", "--max-price-ngn", "15000000",
                "--max-mileage-km", "80000",
            ])

        self.assertEqual(status, 0)
        self.assertEqual(search.call_args.args[0].model, "Camry")
        self.assertIn("2020 Toyota Camry", stdout.getvalue())
        self.assertIn("https://jiji.ng/b — unconfirmed: mileage_km", stdout.getvalue())
        self.assertNotIn("Honda", stdout.getvalue())
        self.assertIn("Could not search cars.ng", stderr.getvalue())

    def test_all_sites_failing_returns_an_error(self):
        result = LiveSearchResult(failed_sites={"jiji.ng": "unavailable"})
        with patch("car_finder.cli.search_live_listings", return_value=result), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            status = main([
                "--make", "Toyota", "--model", "Camry", "--min-year", "2018",
                "--max-year", "2022", "--max-price-ngn", "15000000",
                "--max-mileage-km", "80000",
            ])
        self.assertEqual(status, 1)

    def test_empty_shortlist_explains_omitted_and_rejected_candidates(self):
        result = LiveSearchResult(
            listings=[CarListing("Toyota", "Corolla", 2020, 12_000_000, 60_000)],
            completed_sites=["jiji.ng"],
            site_stats={"jiji.ng": SiteSearchStats(returned=3, sourced=1, missing_source=2)},
        )
        stdout = io.StringIO()
        with patch("car_finder.cli.search_live_listings", return_value=result), \
                contextlib.redirect_stdout(stdout):
            status = main([
                "--make", "Toyota", "--model", "Camry", "--min-year", "2018",
                "--max-year", "2022", "--max-price-ngn", "15000000",
                "--max-mileage-km", "80000",
            ])
        self.assertEqual(status, 0)
        self.assertIn("3 returned, 1 with source evidence", stdout.getvalue())
        self.assertIn("2 omitted without source evidence", stdout.getvalue())
        self.assertIn("Excluded by filters: model (1)", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()

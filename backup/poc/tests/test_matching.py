import unittest
from car_finder.models import CarListing, SearchCriteria
from car_finder.matching import MatchStatus, assess_listing, matches

class MatchingTests(unittest.TestCase):
    def test_year_above_maximum_does_not_match(self):
        car = CarListing("Toyota", "Corolla", 2021, 1_500_000, 50_000)
        criteria = SearchCriteria("Toyota", "Corolla", 2015, 2020, 2_000_000, 100_000)
        self.assertFalse(matches(car, criteria))

    def test_maximum_year_matches(self):
        car = CarListing("Toyota", "Corolla", 2020, 1_500_000, 50_000)
        criteria = SearchCriteria("Toyota", "Corolla", 2015, 2020, 2_000_000, 100_000)
        self.assertTrue(matches(car, criteria))

    def test_make_matches_ignoring_capitalization(self):
        car = CarListing("TOYOTA", "Corolla", 2020, 1_500_000, 50_000)
        criteria = SearchCriteria("Toyota", "Corolla", 2015, 2020, 2_000_000, 100_000)
        self.assertTrue(matches(car, criteria))

    def test_model_matches_ignoring_capitalization(self):
        car = CarListing("Toyota", "COROLLA", 2020, 1_500_000, 50_000)
        criteria = SearchCriteria("Toyota", "Corolla", 2015, 2020, 2_000_000, 100_000)
        self.assertTrue(matches(car, criteria))

    def test_configurable_model_alias_and_optional_filters(self):
        criteria = SearchCriteria(
            "Toyota", "Camry", 2018, 2022, 15_000_000, 80_000,
            min_price_ngn=8_000_000, condition="foreign used",
            transmission="automatic", model_aliases=("Camry XLE",),
        )
        car = CarListing("Toyota", "Camry XLE", 2018, 8_000_000, 80_000,
                         condition="FOREIGN USED", transmission="Automatic")
        self.assertTrue(matches(car, criteria))
        car.price_ngn = 7_999_999
        self.assertEqual(assess_listing(car, criteria).failed_fields, ("price_ngn",))
        car.price_ngn = 8_000_000
        car.transmission = "manual"
        self.assertEqual(assess_listing(car, criteria).failed_fields, ("transmission",))

    def test_unknown_and_conflicting_details_are_not_confirmed_matches(self):
        criteria = SearchCriteria("Toyota", "Camry", 2018, 2022, 15_000_000, 80_000,
                                  condition="foreign used")
        car = CarListing("Toyota", "Camry", 2020, 12_000_000, None)
        result = assess_listing(car, criteria)
        self.assertEqual(result.status, MatchStatus.NEEDS_VERIFICATION)
        self.assertEqual(result.missing_fields, ("mileage_km", "condition"))
        car.year = 2023
        result = assess_listing(car, criteria)
        self.assertEqual(result.status, MatchStatus.REJECTED)
        self.assertEqual(result.failed_fields, ("year",))
        self.assertEqual(result.missing_fields, ("mileage_km", "condition"))

    def test_invalid_numeric_values_are_rejected(self):
        criteria = SearchCriteria("Toyota", "Camry", 2018, 2022, 15_000_000, 80_000)
        for mileage in (-1, True, "60000"):
            with self.subTest(mileage=mileage):
                car = CarListing("Toyota", "Camry", 2020, 12_000_000, mileage)
                self.assertEqual(assess_listing(car, criteria).status, MatchStatus.REJECTED)

    def test_unrequested_model_variants_do_not_match(self):
        criteria = SearchCriteria("Toyota", "Camry", 2018, 2022, 15_000_000, 80_000)
        car = CarListing("Toyota", "Camry XLE", 2020, 12_000_000, 60_000)
        self.assertFalse(matches(car, criteria))

    def test_marketplace_family_and_trim_match_the_requested_variant(self):
        criteria = SearchCriteria(
            "Mercedes-Benz", "GLE 450", 2021, 2025, 93_000_000, 100_000,
            condition="foreign used", transmission="automatic",
            model_aliases=("GLE 450 4MATIC",),
        )
        car = CarListing(
            "Mercedes Benz", "GLE-Class", 2021, 70_000_000, 61_000,
            condition="foreign used", transmission="automatic", trim="GLE450 4MATIC",
        )
        self.assertEqual(assess_listing(car, criteria).status, MatchStatus.MATCH)
        car.trim = "GLE 350 4MATIC"
        self.assertEqual(assess_listing(car, criteria).status, MatchStatus.REJECTED)
        car.trim = None
        assessment = assess_listing(car, criteria)
        self.assertEqual(assessment.status, MatchStatus.NEEDS_VERIFICATION)
        self.assertIn("model", assessment.missing_fields)

    def test_consulted_but_uncited_page_requires_verification(self):
        criteria = SearchCriteria("Toyota", "Camry", 2018, 2022, 15_000_000, 80_000)
        car = CarListing("Toyota", "Camry", 2020, 12_000_000, 60_000, source_cited=False)
        assessment = assess_listing(car, criteria)
        self.assertEqual(assessment.status, MatchStatus.NEEDS_VERIFICATION)
        self.assertEqual(assessment.missing_fields, ("source citation",))

if __name__ == "__main__":
    unittest.main()

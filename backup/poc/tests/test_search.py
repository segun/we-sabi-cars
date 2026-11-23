import unittest
from car_finder.models import CarListing, SearchCriteria
from car_finder.search import rank_listings, search_listings

class SearchTests(unittest.TestCase):
    def test_empty_source_does_not_use_sample_cars(self):
        criteria = SearchCriteria("Mercedes-Benz", "GLE 450", 2021, 2025, 90_000_000, 80_000)
        self.assertEqual(search_listings(criteria, listings=[]), [])

    def test_ranking_balances_price_year_and_mileage(self):
        cheap = CarListing("Toyota", "Camry", 2018, 10_000_000, 80_000)
        newer = CarListing("Toyota", "Camry", 2022, 11_000_000, 20_000)
        expensive = CarListing("Toyota", "Camry", 2018, 15_000_000, 80_000)
        self.assertEqual(rank_listings([cheap, expensive, newer]), [newer, cheap, expensive])

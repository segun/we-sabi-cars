import json
import unittest

from car_finder.validation import criteria_from_arguments


class CriteriaValidationTests(unittest.TestCase):
    def setUp(self):
        self.arguments = {
            "make": "Mercedes-Benz",
            "model": "GLE 450",
            "min_year": 2021,
            "max_year": 2025,
            "max_price_ngn": 90_000_000,
            "max_mileage_km": 100_000,
        }

    def test_valid_arguments_create_criteria(self):
        criteria = criteria_from_arguments(json.dumps(self.arguments))

        self.assertEqual(criteria.model, "GLE 450")
        self.assertEqual(criteria.max_price_ngn, 90_000_000)

    def test_minimum_year_after_maximum_is_rejected(self):
        self.arguments["min_year"] = 2026

        with self.assertRaises(ValueError):
            criteria_from_arguments(json.dumps(self.arguments))

    def test_negative_max_mileage(self):
        self.arguments["max_mileage_km"] = -1

        with self.assertRaises(ValueError):
            criteria_from_arguments(json.dumps(self.arguments))

    def test_zero_max_mileage(self):
        self.arguments["max_mileage_km"] = 0
        
        criteria = criteria_from_arguments(json.dumps(self.arguments))
        self.assertEqual(criteria.max_mileage_km, 0)

    def test_minimum_price_cannot_exceed_maximum(self):
        self.arguments["min_price_ngn"] = 100_000_000
        with self.assertRaises(ValueError):
            criteria_from_arguments(json.dumps(self.arguments))

    def test_invalid_numeric_type_is_rejected(self):
        self.arguments["max_mileage_km"] = True
        with self.assertRaises(ValueError):
            criteria_from_arguments(json.dumps(self.arguments))

    def test_missing_fields_report_validation_error(self):
        del self.arguments["make"]
        with self.assertRaises(ValueError):
            criteria_from_arguments(json.dumps(self.arguments))

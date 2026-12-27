import unittest
from unittest.mock import patch

from review_suggested_rules import category_matches, choose_category


class CategoryTests(unittest.TestCase):
    categories = ["Auto Fuel", "Auto Service", "Travel", "Travel Insurance"]

    def test_prefix_and_exact(self):
        self.assertEqual(category_matches(self.categories, "AUTO"), self.categories[:2])
        self.assertEqual(category_matches(self.categories, "auto f"), ["Auto Fuel"])
        self.assertEqual(category_matches(self.categories, "travel"), ["Travel"])

    @patch("builtins.print")
    def test_retries_and_number(self, _):
        with patch("review_suggested_rules.category_input", side_effect=["0", "unknown", "auto", "2"]):
            self.assertEqual(choose_category(self.categories, None), "Auto Service")

    @patch("builtins.print")
    def test_keep_current(self, _):
        with patch("review_suggested_rules.category_input", return_value=""):
            self.assertEqual(choose_category(self.categories, "Travel"), "Travel")

import csv
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import merchants
import prepare_budget_upload as parser
from review_suggested_rules import review_queue


class MerchantTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "private" / "merchants.sqlite3"
        self.enterContext(patch("merchants.DATABASE", self.db))
        self.enterContext(patch.object(parser, "COVERAGE_PATH", self.root / "coverage.csv"))
        self.enterContext(redirect_stdout(io.StringIO()))

    def test_private_storage(self):
        with patch.object(merchants, "PROJECT_ROOT", self.root):
            with self.assertRaisesRegex(ValueError, "outside"):
                merchants.remember("MAPLE", "Dining")
        self.assertFalse(self.db.exists())
        merchants.remember("MAPLE", "Dining")
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)
        with patch("sys.argv", ["merchants", "--forget", "maple"]):
            merchants.main()
        self.assertEqual(merchants.mappings(), {})

    def test_reject_shared_or_hard_linked_database(self):
        merchants.remember("MAPLE", "Dining")
        self.db.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            merchants.mappings()
        self.db.chmod(0o600)
        (self.root / "copy").hardlink_to(self.db)
        with self.assertRaisesRegex(ValueError, "hard-linked"):
            merchants.remember("MAPLE", "Groceries")

    def test_normalization_and_priority(self):
        merchants.remember("MAPLE MARKET", "Groceries")
        rows = {name: (("PSECU", "", "", name), "Dining") for name in
                ["SQ *Maple Market #123", "PAYPAL *MAPLE MARKET", "maple  market 1234",
                 "Maple Market Cafe", "CHECK 1234"]}
        self.assertFalse(merchants.apply_merchants(rows, {"Dining"}))
        self.assertEqual(merchants.apply_merchants(rows, {"Groceries", "Dining"}), set(list(rows)[:3]))
        self.assertEqual(rows["maple  market 1234"][1], "Groceries")
        self.assertFalse(merchants.merchant_key("CHECK 1234"))

    def test_local_review_then_reimport(self):
        rules = self.root / "rules.json"
        rules.write_text(json.dumps({"Dining": [], "Uncategorized": []}))
        source = self.root / "bank.csv"
        source.write_text("Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
                          "2026-01-01,2026-01-02,0000,SP MAPLE CAFE,Other,1,\n"
                          "2026-01-02,2026-01-03,0000,Maple Cafe #54,Other,2,\n")
        review = self.root / "queue.csv"
        output = self.root / "out.csv"
        args = ["prepare", "--discover", str(source), "--rules", str(rules)]
        with patch("sys.argv", args + ["--review-only", "-o", str(review)]):
            parser.main()
        with patch("builtins.input", side_effect=["r", "n", "q"]), \
                patch("review_suggested_rules.category_input", return_value="din"):
            self.assertFalse(review_queue(review, rules, None))
        self.assertFalse(self.db.exists())
        with patch("builtins.input", side_effect=["r", "y"]), \
                patch("review_suggested_rules.category_input", return_value="din"):
            self.assertTrue(review_queue(review, rules, None))
        with patch("sys.argv", args + ["-o", str(output)]):
            parser.main()
        with output.open() as stream:
            self.assertEqual([(r["category"], r["evaluator"]) for r in csv.DictReader(stream)],
                             [("Dining", "MERCHANT")] * 2)
        with parser.COVERAGE_PATH.open() as stream:
            self.assertEqual([r["regex_matched"] for r in csv.DictReader(stream)], ["0", "0"])

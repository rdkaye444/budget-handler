import argparse
from contextlib import redirect_stderr, redirect_stdout
import csv
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import combine_transactions as bank
import prepare_budget_upload as p


class LocalImportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(patch("merchants.DATABASE", self.root / "merchants.sqlite3"))
        self.enterContext(patch.object(p, "COVERAGE_PATH", self.root / "coverage.csv"))
        self.run_process = self.enterContext(patch.object(p.subprocess, "run"))
        self.rules = self.root / "rules.json"
        self.rules.write_text(json.dumps({"Dining": [], "Uncategorized": []}))
        self.source = self.root / "bank.csv"
        self.output = self.root / "upload.csv"
        self.row = ["2026-01-03", "", "0000", "Cafe", "Other", "10", ""]
        bank.write_transactions(self.source, [self.row], bank.DISCOVER_HEADER)

    def prepare(self, *args):
        with patch("sys.argv", ["prepare", "--rules", str(self.rules), *map(str, args)]):
            return p.main()

    def test_bank_validation(self):
        for row in [self.row[:5] + ["", ""], self.row[:5] + ["NaN", ""]]:
            with self.assertRaises(ValueError):
                bank.discover_transaction(row)
        with self.assertRaisesRegex(ValueError, "too few"):
            bank.psecu_transaction(["date"])
        with self.assertRaisesRegex(ValueError, "line 1"):
            list(bank.parse_transactions(io.StringIO("wrong"), "bank", bank.DISCOVER_HEADER,
                                         bank.discover_transaction))

    def test_combine_legacy_header_blank_lines_and_protect_inputs(self):
        other = self.root / "other.csv"
        other.write_text("youtDate," + ",".join(bank.PSECU_HEADER[1:]) +
                         "\n\n01/05/2026 09:30:00 AM,Shop, Inc,1.25,50,,,Other\n")
        args = ["combine", "--discover", str(self.source), "--psecu", str(other)]
        with patch.object(bank, "DEFAULT_COMBINED_PATH", self.output), patch("sys.argv", args):
            bank.main()
        with self.output.open() as stream:
            first, second = csv.DictReader(stream)
        self.assertEqual(first["amount"], "-10")
        self.assertEqual((second["description"], second["amount"]), ("Shop, Inc", "1.25"))
        original = other.read_bytes()
        with patch("sys.argv", args + ["-o", str(other)]), self.assertRaises(SystemExit):
            bank.main()
        self.assertEqual(other.read_bytes(), original)

    def test_month_and_overlap(self):
        self.assertEqual(p.parse_month("2026-01"), "2026-01")
        for month in ("2026-13", "01", "2026-1"):
            with self.assertRaises(argparse.ArgumentTypeError):
                p.parse_month(month)
        bank.write_transactions(self.source, [self.row, self.row], bank.DISCOVER_HEADER)
        batch = p.load_batch([self.source, self.source], [], ([], [], []), "2026-01")
        self.assertEqual(len(batch), 2)

    def test_invalid_rule_map_and_entries(self):
        for data in ([], {}, {"Uncategorized": "wrong"}):
            self.rules.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                p.load_rules(self.rules)
        for entry in (None, {"extra": "x"}, "", {"source": "Other"}, {}, {"original_category": "Other"}):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                p.compile_rule("Dining", entry, "test")
        report, = p.review_rule_suggestions([("id", "Dining", {}, "")], {}, {}, ([], [], []))
        self.assertIn("requires a description", report["error"])

    def test_decision_validation(self):
        valid = ["id", "Dining"]
        for rows in ([], [valid, valid], [["id", "Unknown"]], [["", "Dining"]]):
            bank.write_transactions(self.output, rows, p.DECISION_HEADER)
            with self.assertRaises(ValueError):
                p.load_decisions(self.output, {"id": self.row}, {"Dining"})
        with self.assertRaisesRegex(ValueError, "expected"):
            p.load_decisions(self.source, {}, {})

    def test_cli_rejects_ambiguous_input(self):
        for args in ([], ["--from-drive"], ["--from-drive", "--interactive", "--month", "2026-01",
                                            "--discover", self.source],
                     ["--review-only", "--discover", self.source],
                     ["--review-only", "--discover", self.source, "-o", self.source]):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.prepare(*args)
        self.run_process.assert_not_called()

    def test_drive_dispatch(self):
        self.run_process.return_value.returncode = 3
        self.assertEqual(self.prepare("--from-drive", "--interactive", "--month", "2026-01"), 3)
        self.assertIn("2026-01", self.run_process.call_args.args[0])

    def test_interrupted_then_completed_review(self):
        args = ["--discover", self.source, "--interactive", "-o", self.output]
        self.output.write_text("prior export")
        with patch("builtins.input", side_effect=KeyboardInterrupt):
            self.prepare(*args)
        self.assertEqual(self.output.read_text(), "prior export")
        self.run_process.assert_not_called()
        with patch("builtins.input", side_effect=["m"]), \
                patch("review_suggested_rules.category_input", return_value="din"):
            self.prepare(*args)
        self.run_process.assert_called_once()
        self.assertIn("--confirm", self.run_process.call_args.args[0])
        with self.output.open() as stream:
            record, = csv.DictReader(stream)
        self.assertEqual((record["category"], record["evaluator"]), ("Dining", "MANUAL"))
        decisions = bank.intermediate_path(self.output.with_suffix(p.REVIEW_SUFFIX)).with_suffix(p.DECISIONS_SUFFIX)
        self.prepare("--discover", self.source, "--decisions", decisions, "-o", self.output)
        self.run_process.assert_called_once()

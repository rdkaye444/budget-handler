from contextlib import redirect_stdout, redirect_stderr
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import prepare_budget_upload as p
import review_suggested_rules as review
from combine_transactions import write_transactions


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.rules = self.root / "rules.json"
        self.rules.write_text(json.dumps({"Dining": [], "Grocery Stores": [], "Uncategorized": []}))
        self.enterContext(patch("merchants.DATABASE", self.root / "merchants.sqlite3"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))
        self.row = ("Discover", "2026-01-01", "", "CAFE123", "Other")

    def run_cli(self, args, answers):
        with patch("sys.argv", ["review", "--rules", str(self.rules), *map(str, args)]), \
                patch("builtins.input", side_effect=answers):
            review.main()

    def review_one(self, answers, suggestions=(), choices=()):
        categories, rules = p.load_rules(self.rules)
        self.saved = Mock()
        with patch("builtins.input", side_effect=answers), \
                patch.object(review, "category_input", side_effect=choices), \
                patch.object(review, "suggest_category", side_effect=suggestions):
            return review.review_transactions({"id": (self.row, "")}, ["id"], categories, rules,
                                              self.rules, None, {}, self.saved)

    def test_examples_are_disposable(self):
        original = self.rules.read_bytes()
        self.run_cli(["--examples"], ["?", "a", "r", ""])
        self.assertIn("Approved: 1 | Rejected: 1 | Deferred: 1", self.output.getvalue())
        self.assertIn("Conflicting regex categories", self.output.getvalue())
        self.run_cli(["--examples"], [EOFError])
        self.assertIn("Unreviewed: 3", self.output.getvalue())
        self.assertEqual(self.rules.read_bytes(), original)

    def test_invalid_cli_combinations(self):
        for args in (["--examples", "file"], ["--review", "queue", "--upload", "file"]):
            with self.assertRaises(SystemExit):
                self.run_cli(args, [])

    def test_agent_retry_and_manual_override(self):
        self.assertTrue(self.review_one(["s", "g", "g", "c", "m"],
                                        [ValueError("offline"), ("Dining", "A cafe", None)], ["gro"]))
        self.saved.assert_called_once_with("id", "Grocery Stores")
        self.assertIn("offline", self.output.getvalue())

    def test_agent_rule_validation(self):
        proposals = ["bad", {"description": "["}, {"description": "^OTHER"},
                     {"description": "^CAFE", "source": None}]
        self.assertTrue(self.review_one(["g", "s"] * 4 + ["y"],
                                        [("Dining", "Cafe", x) for x in proposals]))
        self.assertEqual(json.loads(self.rules.read_text())["Dining"], [{"description": "^CAFE"}])
        self.saved.assert_not_called()

    def test_exact_decline_then_numeric_prefix(self):
        self.assertTrue(self.review_one(["m", "e", "n", "p", "wrong", "p", "CAFE", "y"],
                                        choices=["", "din"]))
        _, rules = p.load_rules(self.rules)
        self.assertEqual(p.match_category((*self.row[:3], "CAFE987", "Other"), rules), "Dining")
        self.assertIsNone(p.match_category((*self.row[:3], "CAFETERIA", "Other"), rules))

    def test_defer_uncategorized_merchant(self):
        self.assertFalse(self.review_one(["r", "d"], choices=["unc"]))
        self.saved.assert_not_called()

    def test_terminal_editing_and_restoration(self):
        with patch("sys.stdin") as stream, patch("sys.stdout") as out, \
                patch("termios.tcgetattr", return_value=["original"]), \
                patch("tty.setcbreak"), patch("termios.tcsetattr") as restore:
            stream.read.side_effect = list("ax\b\x15di\t\n")
            self.assertEqual(review.category_input(["aa", "ab", "ac", "ad", "Dining"]), "di")
            self.assertIn("(+1)", str(out.write.call_args_list))
            stream.read.side_effect = ["\x04"]
            with self.assertRaises(EOFError):
                review.category_input(["Dining"])
            self.assertEqual(restore.call_count, 2)
            self.assertEqual(restore.call_args.args[-1], ["original"])

    def test_report_approval_and_duplicate(self):
        report = self.root / "report.json"
        upload = self.root / "upload.csv"
        record = dict(source="Discover", description="CAFE", transaction_id="id", original_category="Other",
                      category="Dining", evaluator="AGENT", explanation="Cafe")
        write_transactions(upload, [record.values()], record.keys())
        args = [report, "--upload", upload]
        report.write_text("[]")
        self.run_cli(args, [])
        self.assertIn("no suggested rules", self.output.getvalue())
        candidate = dict(category="Unknown", rule={"description": "^CAFE"}, suggested_by=["id"], matches=[])
        report.write_text(json.dumps([candidate]))
        with patch.object(review, "category_input", side_effect=["", "din"]):
            self.run_cli(args, ["a", "c", "c", "a"])
        candidate["category"] = "Dining"
        report.write_text(json.dumps([candidate]))
        self.run_cli(args, ["a"])
        self.assertEqual(len(json.loads(self.rules.read_text())["Dining"]), 1)
        self.assertIn("already in the category", self.output.getvalue())
        candidate["suggested_by"] = ["missing"]
        report.write_text(json.dumps([candidate]))
        with self.assertRaises(SystemExit):
            self.run_cli(args, [])
        report.write_text("{}")
        with self.assertRaises(ValueError):
            review.load_report(report)

    def test_upload_snapshot_integrity(self):
        path = self.root / "snapshot.csv"
        header = ["source", "description", "transaction_id", "original_category", "category"]
        row = ["Discover", "Cafe", "id", "Other", "Dining"]
        for rows in ([row, row], [row[:-1]], [row + ["extra"]]):
            write_transactions(path, rows, header)
            with self.assertRaises(ValueError):
                review.load_upload(path)
        path.write_text("bad header")
        with self.assertRaises(ValueError):
            review.load_upload(path)

    def test_queue_resumes_manual_choice(self):
        path = self.root / "pending.csv"
        write_transactions(path, [["id"]], ["transaction_id"])
        write_transactions(path.with_suffix(p.REVIEW_BATCH_SUFFIX), [["Discover", "Cafe", "id", "Other", ""]],
                           ["source", "description", "transaction_id", "original_category", "category"])
        with patch.object(review, "category_input", return_value="din"):
            self.run_cli(["--review", path], ["m"])
        self.run_cli(["--review", path], [])
        self.assertIn("Include --decisions", self.output.getvalue())
        write_transactions(path, [["missing"]], ["transaction_id"])
        with self.assertRaises(SystemExit):
            self.run_cli(["--review", path], [])

    def test_rule_warnings(self):
        candidate = {"category": "Dining", "rule": "^CAFE", "suggested_by": [], "matches": []}
        self.assertIn("no matches", review.show_candidate(candidate, 1, 1, "Dining"))
        match = p.simulate_rule_match("id", self.row, "Dining", ([], [], []), 0,
                                      p.compile_rule("Dining", "^CAFE", "test")[1])
        match["resulting_regex_category"] = None
        self.assertIn("priority", review.show_candidate(candidate, 1, 1, "Dining", [match]))

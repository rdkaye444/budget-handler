import unittest
from datetime import date
from unittest.mock import Mock, patch

import validate_budget_rollups as r


class RollupTests(unittest.TestCase):
    def setUp(self):
        self.transactions = [r.TRANSACTION_COLUMNS]
        months, labels, actuals, formulas = [2026], ["Category"], ["Dining"], [""]
        for month in range(1, 13):
            months.extend([(date(2026, month, 1) - r.SHEETS_EPOCH).days, ""])
            labels.extend(["Budgeted", "Actual"])
            actuals.extend(["", 0])
            formulas.extend(["", "=SUMIFS()"])
        self.rollup = [months, labels, actuals]
        self.formulas = [formulas]

    def check(self):
        return r.validate_rollups(self.transactions, self.rollup, self.formulas)

    def test_sheet_read_and_reconciliation(self):
        self.transactions.extend([
            [], ["bank", "2025-12-31"], ["bank", "2026-01-01", "", "", "dining", -10.15],
            ["bank", "2026-01-31", "", "", "Dining", 0.05],
            ["bank", "2026-12-31", "", "", "DINING", 7],
        ])
        self.rollup[2][2] = -10.10
        self.rollup[2][24] = 7
        api = Mock()
        api.batchGet.return_value.execute.return_value = {"valueRanges": [
            {"values": self.transactions}, {"values": self.rollup}]}
        api.get.return_value.execute.return_value = {"values": self.formulas}
        result = r.read_rollup_validation(api, "sheet")
        self.assertEqual(result, (2026, 3, 1, 12, []))
        with patch("builtins.print"):
            self.assertTrue(r.report_rollup_validation("test", result))

    def test_reject_invalid_layout(self):
        for data, grid, reason in [
            ([], self.rollup, "headers"), ([["wrong"]], self.rollup, "headers"),
            (self.transactions, [], "four-digit"), (self.transactions, [[99]], "four-digit"),
            (self.transactions, [[2026]], "Category"),
            (self.transactions, self.rollup[:2] + [[]], "no category"),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                r.validate_rollups(data, grid, [])

    def test_report_all_discrepancies(self):
        self.transactions.extend([["bank", "bad"], ["bank", "2026-01-01", "", "", "Unknown"],
                                  ["bank", "2026-02-01", "", "", "Dining", float("inf")]])
        self.rollup[0][1] = "bad"
        self.rollup[1][2] = "Totals"
        self.rollup.extend([[], ["", 1], ["DINING"]])
        self.rollup[2][2:5] = [10, "", "bad"]
        self.formulas[0][2] = "10"
        result = self.check()
        for address in ("B1:", "B2:C2", "A5:", "A6:", "Transactions!B2", "Transactions!E3",
                        "Transactions!F4", "C3 (Dining", "E3 (Dining", "formula is missing"):
            self.assertIn(address, "\n".join(result[-1]))
        with patch("builtins.print"):
            self.assertFalse(r.report_rollup_validation("test", result))

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from googleapiclient.errors import HttpError
from httplib2 import Response

import upload_budget_to_sheets as u
from combine_transactions import write_transactions


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "upload.csv"
        self.enterContext(patch.object(u, "ENV_PATH", self.path.parent / ".env"))
        self.enterContext(patch.dict(os.environ, {"BUDGET_TEMPLATE_ID": "protected"}, clear=True))
        self.enterContext(patch("builtins.print"))
        self.row = dict.fromkeys(u.UPLOAD_HEADER, "")
        self.row.update(transaction_id="id", category="Dining", amount="12", transaction_date="2026-01-01")
        self.api = Mock()

    def test_csv_validation_and_duplicates(self):
        row = list(self.row.values())
        write_transactions(self.path, [row, row], u.UPLOAD_HEADER)
        self.assertEqual(u.load_transactions(self.path), ({"id": self.row}, 1))
        for records in ([row[:-1]], [row + ["more"]], [[""] * len(row)], [row, ["different", *row[1:]]]):
            write_transactions(self.path, records, u.UPLOAD_HEADER)
            with self.assertRaises(ValueError):
                u.load_transactions(self.path)
        self.path.write_text("wrong header")
        with self.assertRaisesRegex(ValueError, "header"):
            u.load_transactions(self.path)

    def test_target_configuration(self):
        with self.assertRaises(ValueError):
            u.load_budget_target(self.path)
        self.path.write_text("BUDGET_FOLDER_ID=folder\nBUDGET_SPREADSHEET_NAME='Test Sheet'\n")
        self.assertEqual(u.load_budget_target(self.path), ("folder", "Test Sheet"))
        self.path.write_text("BUDGET_FOLDER_ID=two words")
        with self.assertRaisesRegex(ValueError, "invalid"):
            u.load_budget_target(self.path)

    def test_reject_unsafe_destinations(self):
        execute = self.api.files.return_value.list.return_value.execute
        for ids, message in [([], "create a copy"), (["a", "b"], "more than one"), (["protected"], "template")]:
            execute.return_value = {"files": [{"id": i} for i in ids]}
            with self.assertRaisesRegex(ValueError, message):
                u.find_budget_sheet(self.api, "folder", "Test")

    def test_sheet_integrity(self):
        self.api.get.return_value.execute.return_value = {"sheets": []}
        with self.assertRaisesRegex(ValueError, "tab"):
            u.read_sheet_ids(self.api, "sheet")
        self.api.get.return_value.execute.return_value = {
            "sheets": [{"properties": {"title": u.TAB, "sheetId": 1}}]}
        values = self.api.values.return_value.get.return_value.execute
        for rows in ([], [["bad"]], [u.UPLOAD_HEADER, ["no id"]]):
            values.return_value = {"values": rows}
            with self.assertRaises(ValueError):
                u.read_sheet_ids(self.api, "sheet")
        values.return_value = {"values": [u.UPLOAD_HEADER, [], list(self.row.values())]}
        self.assertEqual(u.read_sheet_ids(self.api, "sheet"), (1, {"id"}))

    def send(self, **kwargs):
        return u.upload(self.api, "sheet", {"id": self.row}, 0, **kwargs)

    @patch("upload_budget_to_sheets.read_sheet_ids", return_value=(1, set()))
    def test_no_write_paths(self, read):
        self.assertEqual(self.send(dry_run=True).status, "dry-run")
        with patch("builtins.input", side_effect=EOFError):
            self.assertEqual(self.send(dry_run=False, confirm=True).status, "declined")
        self.row["amount"] = "nan"
        with self.assertRaisesRegex(ValueError, "invalid date or amount"):
            self.send(dry_run=False)
        self.api.batchUpdate.assert_not_called()

    @patch("upload_budget_to_sheets.read_sheet_ids")
    def test_http_error_reconciliation_without_retry(self, read):
        execute = self.api.batchUpdate.return_value.execute
        for status in (400, 429, 503):
            execute.reset_mock()
            execute.side_effect = HttpError(Response({"status": status}), b"error")
            read.side_effect = [(1, set()), (1, {"id"})]
            if status == 400:
                with self.assertRaises(HttpError):
                    self.send(dry_run=False)
            else:
                self.assertEqual(self.send(dry_run=False).status, "complete")
            execute.assert_called_once_with(num_retries=0)

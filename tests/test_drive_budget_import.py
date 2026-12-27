"""Regression tests for Drive imports without sending data to Google or OpenAI."""

from contextlib import redirect_stdout
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from budget_ledger import open_ledger
from drive_budget_import import FOLDER_MIME, run_import
from prepare_budget_upload import UPLOAD_HEADER, load_batch


HEADER = b"Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
REPEATED = b"2026-10-31,2026-11-02,0000,CAFE,Other,12.34,\n"
OTHER = b"2026-10-30,,0000,MARKET,Other,10,\n"
NOVEMBER = b"2026-11-02,,0000,CAFE,Other,2,\n"
PSECU_HEADER = b"Date,Transaction Description,Amount,Balance,Check/Misc.,Note,Category\n"


class FakeDrive:
    def __init__(self):
        self.contents = {
            "export-a": HEADER + REPEATED * 2 + OTHER + NOVEMBER,
            "export-b": HEADER + REPEATED,
            "export-c": PSECU_HEADER + b'10/02/2026 09:30:00 AM,ACME,-5,200,,,Food\n',
        }
        self.service = Mock()
        self.service.files.return_value.list.side_effect = self.list_request
        self.service.files.return_value.get_media.side_effect = self.download_request

    def list_request(self, *, q, pageToken, **kwargs):
        parent = q.split("'")[1]
        if parent == "inbox":
            if pageToken is None:
                return request({"files": [folder("discover", "Discover")], "nextPageToken": "next"})
            items = [folder("psecu", "PSECU")]
        elif parent == "discover":
            items = [self.file("export-a"), self.file("export-b"), folder("ignored", "notes.csv")]
        elif parent == "psecu":
            items = [self.file("export-c")]
        else:
            return request({"files": [{"id": "budget-2026" if "2026 Budget" in q else "budget-2027"}]})
        return request({"files": items})

    def file(self, file_id):
        checksum = hashlib.md5(self.contents[file_id], usedforsecurity=False).hexdigest()
        return {"id": file_id, "name": file_id + ".csv", "mimeType": "text/csv", "md5Checksum": checksum}

    def download_request(self, *, fileId, **kwargs):
        return request(self.contents[fileId])


def request(result):
    operation = Mock()
    operation.execute.return_value = result
    return operation


def folder(file_id, name):
    return {"id": file_id, "name": name, "mimeType": FOLDER_MIME}


class FakeSheets:
    def __init__(self):
        self.year = 2026
        self.online = {}
        self.got_append = []
        self.timeout = None
        self.reader, self.writer = Mock(), Mock()
        self.reader.values.return_value.get.side_effect = lambda **kwargs: request({"values": [[self.year]]})
        self.writer.get.side_effect = lambda **kwargs: request(
            {"sheets": [{"properties": {"sheetId": 0, "title": "Transactions"}}]}
        )
        self.writer.values.return_value.get.side_effect = self.values_request
        self.writer.batchUpdate.side_effect = self.append_request

    def values_request(self, *, spreadsheetId, **kwargs):
        return request({"values": [list(UPLOAD_HEADER), *self.online.get(spreadsheetId, [])]})

    def append_request(self, *, spreadsheetId, body):
        operation = Mock()
        operation.execute.side_effect = lambda **kwargs: self.append(spreadsheetId, body, kwargs)
        return operation

    def append(self, spreadsheet_id, body, options):
        assert options == {"num_retries": 0}
        self.got_append.append(spreadsheet_id)
        if self.timeout == "before":
            raise TimeoutError
        rows = self.online.setdefault(spreadsheet_id, [])
        for row in body["requests"][0]["appendCells"]["rows"]:
            rows.append([next(iter(cell["userEnteredValue"].values())) if "userEnteredValue" in cell else ""
                         for cell in row["values"]])
        if self.timeout == "after":
            raise TimeoutError


class DriveImportTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(temp)
        self.enterContext(patch("merchants.DATABASE", self.directory / "merchants.sqlite3"))
        self.history = self.directory / "regex_coverage.csv"
        self.enterContext(patch("prepare_budget_upload.COVERAGE_PATH", self.history))
        self.enterContext(patch.dict(os.environ, BUDGET_TEMPLATE_ID="test-template"))
        self.ledger_path = self.directory / "ledger.sqlite3"
        self.output = self.directory / "upload_ready.csv"
        self.rules = self.directory / "rules.json"
        self.rules.write_text(json.dumps({"Dining": [], "Groceries": ["^ACME"], "Uncategorized": []}))
        self.drive = FakeDrive()
        self.sheets = FakeSheets()
        self.target = ("target-folder", "2026 Budget")
        self.enterContext(patch("drive_budget_import.load_budget_target", side_effect=lambda path: self.target))
        self.validation = self.enterContext(patch(
            "drive_budget_import.read_rollup_validation", return_value=(2026, 4, 0, 36, [])
        ))
        self.enterContext(patch("review_suggested_rules.suggest_category", side_effect=AssertionError("Unexpected model call")))
        self.enterContext(redirect_stdout(io.StringIO()))

    def run_batch(self, answers=(), month="2026-10"):
        with open_ledger(self.ledger_path) as ledger, patch("builtins.input", side_effect=answers) as prompt:
            status = run_import(self.drive.service, self.sheets.reader, self.sheets.writer, ledger,
                                "inbox", month, self.rules, self.output)
        return status, prompt.call_count

    def confirmations(self):
        with open_ledger(self.ledger_path) as ledger:
            return ledger.connection.execute(
                "SELECT spreadsheet_id, COUNT(*) FROM upload_confirmations GROUP BY spreadsheet_id"
            ).fetchall()

    def test_review_resumes_then_confirmed_upload_deduplicates(self):
        # One one-time decision is saved before quitting. The next review saves
        # a prefix rule for the second identical cafe row and for later months.
        self.assertEqual(self.run_batch(["m", "1", "q"])[0], 0)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.confirmations(), [])
        self.assertEqual(self.drive.service.files.return_value.get_media.call_count, 3)

        self.sheets.timeout = "after"
        self.assertEqual(self.run_batch(["p", "1", "CAFE", "y", "m", "2", "y"])[0], 0)
        self.assertEqual(self.confirmations(), [("budget-2026", 4)])
        self.assertEqual(self.sheets.got_append, ["budget-2026"])
        self.assertEqual(self.drive.service.files.return_value.get_media.call_count, 3)
        self.validation.assert_called_once()

        with self.output.open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 4)
        self.assertEqual(sum(row["description"] == "CAFE" for row in rows), 2)
        self.assertTrue(all(row["transaction_date"].startswith("2026-10") for row in rows))
        local_export = self.directory / "export.csv"
        local_export.write_bytes(self.drive.contents["export-a"])
        self.assertTrue(set(load_batch([local_export], [], ([], [], []), "2026-10")) <=
                        {row["transaction_id"] for row in rows})

        self.assertEqual(self.run_batch(), (0, 0))
        self.assertEqual(self.sheets.got_append, ["budget-2026"])
        self.assertEqual(self.run_batch(["n"], month="2026-11"), (0, 1))
        self.assertEqual(self.confirmations(), [("budget-2026", 4)])
        self.assertEqual(self.drive.service.files.return_value.get_media.call_count, 3)

        with self.history.open(newline="") as stream:
            history = list(csv.DictReader(stream))
        self.assertEqual([row["regex_matched"] for row in history], ["1", "1", "3", "1"])
        self.assertEqual([row["total"] for row in history], ["4", "4", "4", "1"])

    def test_remember_merchant_preserves_manual_and_skips_repeat(self):
        self.run_batch(["m", "2", "r", "1", "y", "m", "2", "n"])
        self.assertEqual(self.run_batch(["n"]), (0, 1))
        with self.output.open(newline="") as stream:
            cafes = [(row["category"], row["evaluator"]) for row in csv.DictReader(stream)
                     if row["description"] == "CAFE"]
        self.assertCountEqual(cafes, [("Groceries", "MANUAL"), ("Dining", "MERCHANT")])

    def test_template_protection(self):
        from upload_budget_to_sheets import upload
        for setting in ("test-template", "", "invalid id"):
            with self.subTest(setting=setting), patch.dict(os.environ, BUDGET_TEMPLATE_ID=setting):
                with self.assertRaisesRegex(ValueError, "template"):
                    upload(None, "test-template", {}, 0, False)

    def test_empty_month_history(self):
        self.run_batch(month="2026-12")
        with self.history.open(newline="") as stream:
            row, = csv.DictReader(stream)
        self.assertEqual((row["month"], row["total"], row["regex_matched"]), ("2026-12", "0", "0"))

    def test_revised_file_and_wrong_destination_year(self):
        self.rules.write_text(json.dumps({"Dining": ["^CAFE"], "Groceries": ["^ACME|^MARKET"], "Uncategorized": []}))
        self.assertEqual(self.run_batch(["n"]), (0, 1))
        self.assertEqual(self.confirmations(), [])
        self.assertEqual(self.run_batch(["y"]), (0, 1))
        self.assertEqual(self.confirmations(), [("budget-2026", 4)])
        self.drive.contents["export-a"] = HEADER + NOVEMBER
        with self.assertRaisesRegex(ValueError, "expected 2026"):
            self.sheets.year = 2027
            self.target = ("target-folder", "2027 Budget")
            self.run_batch()
        self.assertEqual(self.drive.service.files.return_value.get_media.call_count, 4)
        self.assertEqual(self.sheets.got_append, ["budget-2026"])
        with self.output.open(newline="") as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), 2)

        self.drive.contents["export-a"] += b"2027-01-02,,0000,CAFE,Other,2,\n"
        self.sheets.timeout = "before"
        self.assertEqual(self.run_batch(["y"], month="2027-01"), (1, 1))
        self.assertEqual(self.confirmations(), [("budget-2026", 4)])
        self.sheets.timeout = None
        self.assertEqual(self.run_batch(["y"], month="2027-01"), (0, 1))
        self.assertEqual(self.confirmations(), [("budget-2026", 4), ("budget-2027", 1)])
        self.assertEqual(self.sheets.got_append, ["budget-2026", "budget-2027", "budget-2027"])

    def test_incomplete_file_does_not_commit_rows(self):
        self.drive.contents["export-a"] = HEADER + REPEATED + b"malformed\n"
        with self.assertRaisesRegex(ValueError, "export-a.csv, line 3"):
            self.run_batch()
        with open_ledger(self.ledger_path) as ledger:
            self.assertEqual(ledger.connection.execute("SELECT COUNT(*) FROM source_versions").fetchone()[0], 0)
            self.assertEqual(ledger.connection.execute("SELECT COUNT(*) FROM transactions").fetchone()[0], 0)
        self.assertFalse(self.output.exists())
        self.assertEqual(self.sheets.got_append, [])


if __name__ == "__main__":
    unittest.main()

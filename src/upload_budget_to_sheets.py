# /// script
# requires-python = ">=3.11"
# dependencies = ["google-api-python-client>=2,<3", "google-auth>=2,<3"]
# ///
"""Append new budget transactions to the approved Google Sheet."""

import argparse
import csv
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
import fcntl
from http.client import HTTPException
import math
import os
from pathlib import Path
import re
from tempfile import gettempdir

from google.auth.exceptions import GoogleAuthError, TransportError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from budget_env import PROJECT_ROOT, load_env
from prepare_budget_upload import DEFAULT_UPLOAD_PATH, UPLOAD_HEADER


TARGET_SETTINGS = ("BUDGET_FOLDER_ID", "BUDGET_SPREADSHEET_NAME")
ENV_PATH = PROJECT_ROOT / ".env"
DRIVE_READ_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
TAB = "Transactions"
SERVICE_ACCOUNT_PATH = Path.home() / ".config/gdrive-mcp/service-account.json"
SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
ID_INDEX = UPLOAD_HEADER.index("transaction_id")
SHEETS_EPOCH = date(1899, 12, 30)
DATE_FORMAT = {"type": "DATE", "pattern": "yyyy-mm-dd"}
CURRENCY_FORMAT = {"type": "CURRENCY", "pattern": '"$"#,##0.00;-"$"#,##0.00'}


def load_transactions(path):
    rows = {}
    duplicate_count = 0
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if tuple(reader.fieldnames or ()) != UPLOAD_HEADER:
            raise ValueError(f"{path}: header does not match the parser's upload format")
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"{path}, line {reader.line_num}: wrong number of columns")
            transaction_id = row["transaction_id"]
            if not transaction_id.strip() or not row["category"].strip():
                raise ValueError(f"{path}, line {reader.line_num}: transaction_id and category are required")
            if transaction_id in rows:
                if rows[transaction_id] != row:
                    raise ValueError(f"{path}, line {reader.line_num}: conflicting rows for one transaction_id")
                duplicate_count += 1
                continue
            rows[transaction_id] = row
    return rows, duplicate_count


def load_budget_target(path):
    settings = load_env(path, TARGET_SETTINGS)
    folder_id, spreadsheet_name = (
        os.environ.get(name, settings.get(name, "")).strip() for name in TARGET_SETTINGS
    )
    if not re.fullmatch(r"[A-Za-z0-9_-]+", folder_id) or not spreadsheet_name:
        raise ValueError(f"set BUDGET_FOLDER_ID and BUDGET_SPREADSHEET_NAME in {path}")
    return folder_id, spreadsheet_name


def check_upload_target(spreadsheet_id):
    key = "BUDGET_TEMPLATE_ID"
    settings = load_env(ENV_PATH, {key})
    template_id = os.environ.get(key, settings.get(key, "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", template_id):
        raise ValueError(f"set {key} in {ENV_PATH} to the protected template spreadsheet ID")
    if spreadsheet_id == template_id:
        raise ValueError("the template cannot be used as an upload target")


def find_budget_sheet(drive, folder_id, spreadsheet_name):
    escaped_name = spreadsheet_name.replace('\\', '\\\\').replace("'", '\\' + "'")
    query = (
        f"'{folder_id}' in parents and trashed = false and name = '{escaped_name}' "
        "and mimeType = 'application/vnd.google-apps.spreadsheet'"
    )
    files = []
    page_token = None
    while True:
        result = drive.files().list(
            q=query, fields="nextPageToken,files(id)", pageToken=page_token,
            supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute()
        files.extend(result.get("files", []))
        page_token = result.get("nextPageToken")
        if page_token is None or len(files) > 1:
            break
    if not files:
        raise ValueError(f"create a copy named {spreadsheet_name!r} in the configured Drive folder before uploading")
    if len(files) != 1:
        raise ValueError(f"more than one spreadsheet named {spreadsheet_name!r} is in the configured Drive folder")
    spreadsheet_id = files[0]["id"]
    check_upload_target(spreadsheet_id)
    return spreadsheet_id


def read_sheet_ids(api, spreadsheet_id):
    meta = api.get(spreadsheetId=spreadsheet_id, fields="sheets(properties(sheetId,title))").execute()
    sheet = next((s["properties"] for s in meta["sheets"] if s["properties"]["title"] == TAB), None)
    if sheet is None:
        raise ValueError(f"the approved spreadsheet has no {TAB!r} tab")

    last_column = chr(ord("A") + len(UPLOAD_HEADER) - 1)
    values = api.values().get(
        spreadsheetId=spreadsheet_id, range=f"'{TAB}'!A:{last_column}",
        valueRenderOption="UNFORMATTED_VALUE",
    ).execute().get("values", [])
    if not values or tuple(values[0]) != UPLOAD_HEADER:
        raise ValueError(f"the {TAB!r} tab header does not match the upload CSV")
    ids = set()
    for number, row in enumerate(values[1:], 2):
        if not any(value != "" for value in row):
            continue
        if len(row) <= ID_INDEX or not isinstance(row[ID_INDEX], str) or not row[ID_INDEX].strip():
            raise ValueError(f"{TAB} row {number} has data without a transaction_id")
        ids.add(row[ID_INDEX])
    return sheet["sheetId"], ids


def to_sheet_row(row):
    cells = []
    for name in UPLOAD_HEADER:
        value = row[name]
        number_format = None
        if not value and name != "amount" and name != "transaction_date":
            cells.append({})
            continue
        if name in ("transaction_date", "posted_date"):
            entered = {"numberValue": (date.fromisoformat(value) - SHEETS_EPOCH).days}
            number_format = DATE_FORMAT
        elif name in ("amount", "balance"):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError(f"{name} must be a finite number")
            entered = {"numberValue": number}
            number_format = CURRENCY_FORMAT
        else:
            entered = {"stringValue": value}
        cell = {"userEnteredValue": entered}
        if number_format is not None:
            cell["userEnteredFormat"] = {"numberFormat": number_format}
        cells.append(cell)
    return {"values": cells}


@dataclass(frozen=True)
class UploadResult:
    confirmed_ids: frozenset[str]
    status: str


@contextmanager
def sheet_upload_lock(spreadsheet_id):
    # Both the standalone uploader and Drive workflow use the same local lock.
    lock_path = Path(gettempdir()) / f"budget-upload-{spreadsheet_id}.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def upload(api, spreadsheet_id, rows, duplicate_count, dry_run, *, confirm=False, spreadsheet_name=None):
    check_upload_target(spreadsheet_id)
    sheet_id, existing_ids = read_sheet_ids(api, spreadsheet_id)
    confirmed = frozenset(rows.keys() & existing_ids)
    new_rows = {transaction_id: row for transaction_id, row in rows.items() if transaction_id not in existing_ids}
    payload = []
    for transaction_id, row in new_rows.items():
        try:
            payload.append(to_sheet_row(row))
        except (ValueError, OverflowError) as error:
            raise ValueError(f"transaction {transaction_id}: invalid date or amount") from error
    print(f"Skipped {len(confirmed)} already in Google Sheets and {duplicate_count} duplicate row(s) in the CSV.")
    if dry_run:
        print(f"Dry run: {len(payload)} new transaction(s) would be appended.")
        return UploadResult(confirmed, "dry-run")
    if not payload:
        print("No new transactions to append.")
        return UploadResult(confirmed, "complete")
    if confirm:
        try:
            answer = input(f"Append {len(payload)} new transaction(s) to {spreadsheet_name or 'Google Sheets'}? [y/N]: ")
        except (EOFError, KeyboardInterrupt):
            print()
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("Upload skipped.")
            return UploadResult(confirmed, "declined")

    try:
        api.batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{"appendCells": {
                "sheetId": sheet_id,
                "rows": payload,
                "fields": "userEnteredValue,userEnteredFormat.numberFormat",
            }}]},
        ).execute(num_retries=0)
    except HttpError as error:
        if error.resp.status not in (408, 429) and error.resp.status < 500:
            raise
        print("Google did not confirm the append. Checking which transaction IDs are present.")
    except (OSError, HTTPException, TransportError):
        print("The append connection was interrupted. Checking which transaction IDs are present.")

    # Never automatically retry an append whose outcome is unknown.
    _, visible_ids = read_sheet_ids(api, spreadsheet_id)
    confirmed = frozenset(rows.keys() & visible_ids)
    missing = len(rows) - len(confirmed)
    if missing:
        print(f"{missing} transaction(s) could not be confirmed. Rerun to recheck the sheet before appending.")
        return UploadResult(confirmed, "unverified")
    print(f"Confirmed {len(payload)} newly appended transaction(s) in {TAB}.")
    return UploadResult(confirmed, "complete")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=DEFAULT_UPLOAD_PATH, help="parser CSV (default: upload_ready.csv)")
    parser.add_argument("--service-account", type=Path, default=SERVICE_ACCOUNT_PATH, help="local Google service account key")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="read and compare without writing to Google Sheets")
    mode.add_argument("--confirm", action="store_true", help="ask before appending new transactions")
    args = parser.parse_args()
    try:
        rows, duplicate_count = load_transactions(args.input)
        folder_id, spreadsheet_name = load_budget_target(ENV_PATH)
        scope = SHEETS_SCOPE + ".readonly" if args.dry_run else SHEETS_SCOPE
        credentials = service_account.Credentials.from_service_account_file(str(args.service_account), scopes=[scope, DRIVE_READ_SCOPE])
        drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
        spreadsheet_id = find_budget_sheet(drive, folder_id, spreadsheet_name)
        api = build("sheets", "v4", credentials=credentials, cache_discovery=False).spreadsheets()
        with sheet_upload_lock(spreadsheet_id):
            result = upload(api, spreadsheet_id, rows, duplicate_count, args.dry_run,
                            confirm=args.confirm, spreadsheet_name=spreadsheet_name)
        if result.status == "unverified":
            parser.exit(1)
    except HttpError as error:
        parser.exit(1, f"{parser.prog}: Google Sheets returned HTTP {error.resp.status}; "
                       "rerun to recheck transaction IDs before another upload.\n")
    except (OSError, ValueError, csv.Error, GoogleAuthError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

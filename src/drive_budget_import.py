# /// script
# requires-python = ">=3.11"
# dependencies = ["google-api-python-client>=2,<3", "google-auth>=2,<3"]
# ///
"""Run the interactive budget pipeline from a read-only Google Drive CSV inbox."""

import argparse
import hashlib
from io import BytesIO, TextIOWrapper
import os
from pathlib import Path
import re
import sqlite3

from google.auth.exceptions import GoogleAuthError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from budget_env import PROJECT_ROOT, load_env
from merchants import apply_merchants
from budget_ledger import LEDGER_PATH, open_ledger
from combine_transactions import (
    DISCOVER_HEADER, PSECU_HEADER, discover_transaction, intermediate_path, parse_transactions, psecu_transaction,
)
from prepare_budget_upload import (
    DEFAULT_UPLOAD_PATH, SUGGESTIONS_SUFFIX, UPLOAD_HEADER, identify_transactions, load_rules, match_category,
    parse_month, record_regex_coverage, regex_coverage, unresolved_transactions, write_upload_csv,
)
from review_suggested_rules import review_transactions
from upload_budget_to_sheets import (
    DRIVE_READ_SCOPE, ENV_PATH, SERVICE_ACCOUNT_PATH, SHEETS_SCOPE, find_budget_sheet,
    load_budget_target, sheet_upload_lock, upload,
)
from validate_budget_rollups import ROLLUP_TAB, read_rollup_validation, report_rollup_validation


IMPORTS_SETTING = "BUDGET_IMPORTS_FOLDER_ID"
FOLDER_MIME = "application/vnd.google-apps.folder"
BANK_FORMATS = {
    "Discover": (DISCOVER_HEADER, discover_transaction),
    "PSECU": (PSECU_HEADER, psecu_transaction),
}


def load_inbox_id():
    settings = load_env(ENV_PATH, {IMPORTS_SETTING})
    inbox_id = os.environ.get(IMPORTS_SETTING, settings.get(IMPORTS_SETTING, "")).strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", inbox_id):
        raise ValueError(f"set {IMPORTS_SETTING} to the Drive inbox folder ID in {ENV_PATH}")
    return inbox_id


def list_children(drive, folder_id):
    page_token = None
    while True:
        page = drive.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken,files(id,name,mimeType,md5Checksum,version)",
            pageToken=page_token, supportsAllDrives=True, includeItemsFromAllDrives=True,
        ).execute()
        yield from page.get("files", ())
        page_token = page.get("nextPageToken")
        if not page_token:
            return


def discover_exports(drive, inbox_id):
    folders = list(list_children(drive, inbox_id))
    sources = {}
    for bank in BANK_FORMATS:
        matches = [item["id"] for item in folders if item["name"] == bank and item["mimeType"] == FOLDER_MIME]
        if len(matches) != 1:
            raise ValueError(f"expected exactly one {bank!r} subfolder in the shared Drive inbox")
        sources[bank] = matches[0]
    for bank, folder_id in sources.items():
        files = sorted(list_children(drive, folder_id), key=lambda item: (item["name"], item["id"]))
        for file in files:
            if file["name"].lower().endswith(".csv") and not file["mimeType"].startswith("application/vnd.google-apps."):
                yield bank, file


def load_source_version(drive, ledger, bank, file):
    file_id, name = file["id"], file["name"]
    checksum = file.get("md5Checksum")
    version = file.get("version")
    fingerprint = f"md5:{checksum}" if checksum else (f"version:{version}" if version else None)
    cached_id = ledger.cached_version(file_id, bank, fingerprint)
    if cached_id is not None:
        print(f"  {bank}: {name!r} (cached)")
        return cached_id

    content = drive.files().get_media(fileId=file_id, supportsAllDrives=True).execute()
    if checksum:
        if hashlib.md5(content, usedforsecurity=False).hexdigest() != checksum:
            raise ValueError(f"{name!r} changed during download. Rerun to discover its current version.")
    elif version:
        current = drive.files().get(fileId=file_id, fields="version", supportsAllDrives=True).execute()
        if current.get("version") != version:
            raise ValueError(f"{name!r} changed during download. Rerun to discover its current version.")

    header, convert = BANK_FORMATS[bank]
    with TextIOWrapper(BytesIO(content), encoding="utf-8-sig", newline="") as source:
        rows = identify_transactions(parse_transactions(source, name, header, convert))
        version_id = ledger.ingest_version(
            file_id, bank, name, hashlib.sha256(content).hexdigest(), fingerprint, rows,
        )
    print(f"  {bank}: {name!r} (downloaded)")
    return version_id


def review_batch(ledger, rows, saved_decisions, rules_path, month):
    categories, rules = load_rules(rules_path)
    transactions = {
        transaction_id: (row, match_category(row, rules)) for transaction_id, row in rows.items()
    }
    pending = unresolved_transactions(transactions)
    record_regex_coverage("drive", month, len(rows), len(pending))
    print(regex_coverage(len(rows), len(pending)))
    merchant_ids = apply_merchants(transactions, categories)
    pending = unresolved_transactions(transactions)
    decisions = {
        transaction_id: category for transaction_id, category in saved_decisions.items()
        if transaction_id in rows and category in categories
    }
    if not pending.keys() - decisions.keys():
        return transactions, decisions, categories, merchant_ids

    def save_decision(transaction_id, category):
        ledger.save_decision(transaction_id, category)
        print("Saved one-time category to the ledger.")

    review_rows = {
        transaction_id: (row, category if category is not None else decisions.get(transaction_id, ""))
        for transaction_id, (row, category) in transactions.items()
    }
    try:
        complete = review_transactions(
            review_rows, pending, categories, rules, rules_path, None, decisions, save_decision,
        )
    except (EOFError, KeyboardInterrupt):
        print()
        complete = False
    if not complete:
        print("Review paused. Saved rules and decisions will be used on the next run.")
        return None

    categories, rules = load_rules(rules_path)
    transactions = {
        transaction_id: (row, match_category(row, rules)) for transaction_id, row in rows.items()
    }
    pending = unresolved_transactions(transactions)
    print(regex_coverage(len(rows), len(pending)))
    merchant_ids = apply_merchants(transactions, categories)
    pending = unresolved_transactions(transactions)
    if any(decisions.get(transaction_id) not in categories for transaction_id in pending):
        raise ValueError("some rows became unresolved during review. Rerun to review the remaining rows.")
    return transactions, decisions, categories, merchant_ids


def require_budget_year(api, spreadsheet_id, month):
    response = api.values().get(
        spreadsheetId=spreadsheet_id, range=f"'{ROLLUP_TAB}'!A1", valueRenderOption="UNFORMATTED_VALUE",
    ).execute()
    values = response.get("values", [])
    actual_year = values[0][0] if values and values[0] else None
    expected_year = int(month[:4])
    if actual_year != expected_year:
        raise ValueError(f"{ROLLUP_TAB}!A1 is {actual_year!r}; expected {expected_year}. Upload stopped.")


def run_import(drive, reader, writer, ledger, inbox_id, month, rules_path, output):
    print("Discovering Drive CSVs:")
    versions = [
        load_source_version(drive, ledger, bank, file)
        for bank, file in discover_exports(drive, inbox_id)
    ]
    rows, decisions = ledger.transactions_for_month(versions, month)
    print(f"{len(rows)} unique transaction(s) dated {month} across {len(versions)} CSV file(s).")
    if not rows:
        record_regex_coverage("drive", month, 0, 0)
        print(regex_coverage(0, 0))
        return 0

    reviewed = review_batch(ledger, rows, decisions, rules_path, month)
    if reviewed is None:
        return 0
    transactions, decisions, categories, merchant_ids = reviewed
    csv_rows = write_upload_csv(output, transactions, decisions, categories, rules_path, merchant_ids)
    print(f"Upload CSV ready at {output}.")

    folder_id, spreadsheet_name = load_budget_target(ENV_PATH)
    spreadsheet_id = find_budget_sheet(drive, folder_id, spreadsheet_name)
    records = (dict(zip(UPLOAD_HEADER, row, strict=True)) for row in csv_rows)
    upload_rows = {record["transaction_id"]: record for record in records}

    with sheet_upload_lock(spreadsheet_id):
        require_budget_year(reader, spreadsheet_id, month)
        result = upload(writer, spreadsheet_id, upload_rows, 0, False, confirm=True,
                        spreadsheet_name=spreadsheet_name)
        ledger.confirm_uploads(spreadsheet_id, result.confirmed_ids)

    if result.status == "declined":
        print("Transactions still missing from the sheet will be offered on the next run.")
        return 0
    if result.status != "complete":
        return 1
    validation = read_rollup_validation(reader.values(), spreadsheet_id)
    return 0 if report_rollup_validation(spreadsheet_name, validation) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--month", required=True, type=parse_month, metavar="YYYY-MM")
    parser.add_argument("--rules", type=Path, default=PROJECT_ROOT / "category_rules.json")
    parser.add_argument("--output", type=Path, default=DEFAULT_UPLOAD_PATH)
    args = parser.parse_args()
    protected = {path.resolve() for path in (args.rules, ENV_PATH, ENV_PATH.with_name("category_prompt.txt"), SERVICE_ACCOUNT_PATH)}
    outputs = (args.output, intermediate_path(args.output.with_suffix(SUGGESTIONS_SUFFIX)))
    if any(path.resolve() in protected or path.resolve().is_relative_to(LEDGER_PATH.parent.resolve()) for path in outputs):
        parser.error("the upload output must not overwrite configuration, credentials, or the ledger")

    try:
        inbox_id = load_inbox_id()
        reader_credentials = service_account.Credentials.from_service_account_file(
            str(SERVICE_ACCOUNT_PATH), scopes=[DRIVE_READ_SCOPE, SHEETS_SCOPE + ".readonly"],
        )
        drive = build("drive", "v3", credentials=reader_credentials, cache_discovery=False)
        reader = build("sheets", "v4", credentials=reader_credentials, cache_discovery=False).spreadsheets()
        writer_credentials = reader_credentials.with_scopes([SHEETS_SCOPE])
        writer = build("sheets", "v4", credentials=writer_credentials, cache_discovery=False).spreadsheets()
        with open_ledger(LEDGER_PATH) as ledger:
            return run_import(drive, reader, writer, ledger, inbox_id, args.month, args.rules, args.output)
    except HttpError as error:
        parser.exit(1, f"{parser.prog}: Google returned HTTP {error.resp.status}. Saved progress will be used on rerun.\n")
    except (OSError, ValueError, GoogleAuthError, sqlite3.Error) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())

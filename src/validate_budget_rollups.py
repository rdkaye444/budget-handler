# /// script
# requires-python = ">=3.11"
# dependencies = ["google-api-python-client>=2,<3", "google-auth>=2,<3"]
# ///
"""Recompute monthly actuals from Transactions and verify the budget spreadsheet."""

import argparse
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from google.auth.exceptions import GoogleAuthError
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from upload_budget_to_sheets import (
    DRIVE_READ_SCOPE,
    ENV_PATH,
    SERVICE_ACCOUNT_PATH,
    SHEETS_EPOCH,
    SHEETS_SCOPE,
    find_budget_sheet,
    load_budget_target,
)


ROLLUP_TAB = "Monthly Rollup"
CENT = Decimal("0.01")
TRANSACTION_COLUMNS = ("source", "transaction_date", "posted_date", "description", "category", "amount")


def sheet_date(value):
    if type(value) in (int, float):
        return SHEETS_EPOCH + timedelta(days=int(value))
    return date.fromisoformat(str(value))


def money(value):
    if type(value) not in (int, float):
        raise ValueError("expected a numeric amount")
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("expected a finite amount")
    return amount


def cell(row, index):
    return row[index] if index < len(row) else ""


def validate_rollups(transactions, rollup, formulas):
    if not transactions or tuple(transactions[0]) != TRANSACTION_COLUMNS:
        raise ValueError("Transactions!A1:F1 does not have the expected headers")
    year = cell(rollup[0], 0) if rollup else ""
    if type(year) is not int or not 1000 <= year <= 9999:
        raise ValueError(f"{ROLLUP_TAB}!A1 must contain a four-digit year")
    if len(rollup) < 3 or cell(rollup[1], 0) != "Category":
        raise ValueError(f"{ROLLUP_TAB}!A2 must be Category, followed by the category rows")

    issues = []
    for month in range(1, 13):
        budget_column, actual_column = month * 2 - 1, month * 2
        budget_label, actual_label = chr(65 + budget_column), chr(65 + actual_column)
        try:
            valid_month = sheet_date(cell(rollup[0], budget_column)) == date(year, month, 1)
        except (ValueError, OverflowError):
            valid_month = False
        if not valid_month:
            issues.append(f"{budget_label}1: expected the month starting {year}-{month:02d}-01")
        if cell(rollup[1], budget_column) != "Budgeted" or cell(rollup[1], actual_column) != "Actual":
            issues.append(f"{budget_label}2:{actual_label}2: expected Budgeted and Actual headers")

    categories = {}
    for index, row in enumerate(rollup[2:], 3):
        if not any(value != "" for value in row):
            continue
        label = cell(row, 0)
        if not isinstance(label, str) or not label.strip():
            issues.append(f"A{index}: missing category label")
        elif label.casefold() in categories:
            issues.append(f"A{index}: duplicate category {label!r}")
        else:
            categories[label.casefold()] = (index, label, row)
    if not categories:
        raise ValueError(f"{ROLLUP_TAB} has no category rows")

    totals = defaultdict(Decimal)
    included, outside_year = 0, 0
    for index, row in enumerate(transactions[1:], 2):
        if not any(value != "" for value in row):
            continue
        try:
            when = sheet_date(cell(row, 1))
        except (ValueError, OverflowError):
            issues.append(f"Transactions!B{index}: invalid transaction date")
            continue
        if when.year != year:
            outside_year += 1
            continue
        included += 1
        category = cell(row, 4)
        if not isinstance(category, str) or category.casefold() not in categories:
            issues.append(f"Transactions!E{index}: category {category!r} is missing from {ROLLUP_TAB}")
            continue
        try:
            totals[(when.month, category.casefold())] += money(cell(row, 5))
        except ValueError:
            issues.append(f"Transactions!F{index}: amount is not a finite number")

    checked = 0
    for category, (index, label, row) in categories.items():
        formula_row = formulas[index - 3] if index - 3 < len(formulas) else []
        for month in range(1, 13):
            checked += 1
            column = month * 2
            address = f"{chr(65 + column)}{index}"
            expected = totals[(month, category)].quantize(CENT)
            formula = cell(formula_row, column)
            if not isinstance(formula, str) or not formula.startswith("="):
                issues.append(f"{address} ({label}, {year}-{month:02d}): Actual formula is missing")
            actual = cell(row, column)
            try:
                actual_amount = money(actual).quantize(CENT)
            except ValueError:
                issues.append(f"{address} ({label}, {year}-{month:02d}): expected {expected:.2f}, found {actual!r}")
                continue
            if actual_amount != expected:
                issues.append(f"{address} ({label}, {year}-{month:02d}): expected {expected:.2f}, found {actual_amount:.2f}")
    return year, included, outside_year, checked, issues


def read_rollup_validation(api, spreadsheet_id):
    data = api.batchGet(
        spreadsheetId=spreadsheet_id, ranges=["Transactions!A:F", f"'{ROLLUP_TAB}'!A:Y"],
        valueRenderOption="UNFORMATTED_VALUE", dateTimeRenderOption="SERIAL_NUMBER",
    ).execute()["valueRanges"]
    formulas = api.get(
        spreadsheetId=spreadsheet_id, range=f"'{ROLLUP_TAB}'!A3:Y",
        valueRenderOption="FORMULA",
    ).execute().get("values", [])
    return validate_rollups(
        data[0].get("values", []), data[1].get("values", []), formulas,
    )


def report_rollup_validation(spreadsheet_name, validation):
    year, included, outside_year, checked, issues = validation
    print(f"{spreadsheet_name}: checked {checked} monthly Actual cells against {included} transactions for {year}.")
    if outside_year:
        print(f"Skipped {outside_year} transaction(s) from other years.")
    if issues:
        for issue in issues:
            print(f"- {issue}")
        print(f"Validation failed with {len(issues)} issue(s).")
        return False
    print("All monthly Actual values agree with Transactions to the cent.")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service-account", type=Path, default=SERVICE_ACCOUNT_PATH, help="local Google service account key")
    args = parser.parse_args()
    try:
        folder_id, spreadsheet_name = load_budget_target(ENV_PATH)
        credentials = service_account.Credentials.from_service_account_file(
            str(args.service_account), scopes=[DRIVE_READ_SCOPE, SHEETS_SCOPE + ".readonly"]
        )
        drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
        spreadsheet_id = find_budget_sheet(drive, folder_id, spreadsheet_name)
        api = build("sheets", "v4", credentials=credentials, cache_discovery=False).spreadsheets().values()
        validation = read_rollup_validation(api, spreadsheet_id)
    except HttpError as error:
        parser.exit(1, f"{parser.prog}: Google returned HTTP {error.resp.status} while reading the budget spreadsheet\n")
    except (OSError, ValueError, GoogleAuthError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")

    if not report_rollup_validation(spreadsheet_name, validation):
        parser.exit(1)


if __name__ == "__main__":
    main()

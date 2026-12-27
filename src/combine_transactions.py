# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Combine Discover and PSECU transaction exports into one CSV."""

import argparse
import csv
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from itertools import chain
from pathlib import Path
from tempfile import NamedTemporaryFile


DISCOVER_HEADER = (
    "Transaction Date", "Posted Date", "Card No.", "Description",
    "Category", "Debit", "Credit",
)
PSECU_HEADER = (
    "Date", "Transaction Description", "Amount", "Balance", "Check/Misc.",
    "Note", "Category",
)
OUTPUT_HEADER = (
    "source", "transaction_date", "posted_date", "description", "category",
    "amount", "card_number", "balance", "check_misc", "note",
)


INTERMEDIATE_DIRECTORY = "intermediate"


def intermediate_path(path):
    return path.parent / INTERMEDIATE_DIRECTORY / path.name


DEFAULT_COMBINED_PATH = intermediate_path(Path("transactions.csv"))


def money(value):
    amount = Decimal(value)
    if not amount.is_finite():
        raise ValueError("expected a finite amount")
    return amount


def discover_transaction(row):
    transaction_date, posted_date, card, description, category, debit, credit = row
    if not (debit or credit):
        raise ValueError("missing debit and credit amounts")
    amount = money(credit or "0") - money(debit or "0")
    return (
        "Discover", date.fromisoformat(transaction_date).isoformat(),
        date.fromisoformat(posted_date).isoformat() if posted_date else "",
        description, category, format(amount, "f"), card, "", "", "",
    )


def psecu_transaction(row):
    if len(row) < len(PSECU_HEADER):
        raise ValueError("too few columns")
    # PSECU can export commas in the description without quoting the field.
    transaction_date, *description, amount, balance, check_misc, note, category = row
    parsed_date = datetime.strptime(transaction_date, "%m/%d/%Y %I:%M:%S %p")
    return (
        "PSECU", parsed_date.date().isoformat(), "", ",".join(description),
        category, format(money(amount), "f"), "",
        format(money(balance), "f") if balance else "", check_misc, note,
    )


def parse_transactions(source, label, expected_header, convert):
    reader = csv.reader(source, strict=True)
    try:
        header = tuple(column.strip() for column in next(reader, []))
        # Some PSECU AccountHistory exports label the date column youtDate.
        if expected_header == PSECU_HEADER and header[:1] == ("youtDate",):
            header = ("Date", *header[1:])
        if header != expected_header:
            raise ValueError(f"expected columns: {', '.join(expected_header)}")
        for row in reader:
            if row:
                yield convert(row)
    except (csv.Error, InvalidOperation, UnicodeError, ValueError) as error:
        raise ValueError(f"{label}, line {reader.line_num or 1}: {error}") from error


def read_transactions(path, expected_header, convert):
    with path.open(encoding="utf-8-sig", newline="") as source:
        yield from parse_transactions(source, path, expected_header, convert)


def write_transactions(output, transactions, header=OUTPUT_HEADER):
    temporary_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=output.parent, delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            writer = csv.writer(temporary)
            writer.writerow(header)
            writer.writerows(transactions)
        temporary_path.replace(output)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--discover", type=Path, required=True, help="Discover CSV")
    parser.add_argument("--psecu", type=Path, required=True, help="PSECU CSV")
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_COMBINED_PATH,
                        help=f"output CSV (default: {DEFAULT_COMBINED_PATH})")
    args = parser.parse_args()
    try:
        if args.output.resolve() in (args.discover.resolve(), args.psecu.resolve()):
            raise ValueError("output must be a different file from either input")
        discover = read_transactions(args.discover, DISCOVER_HEADER, discover_transaction)
        psecu = read_transactions(args.psecu, PSECU_HEADER, psecu_transaction)
        if args.output == DEFAULT_COMBINED_PATH:
            args.output.parent.mkdir(mode=0o700, exist_ok=True)
        write_transactions(args.output, chain(discover, psecu))
    except (OSError, ValueError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    main()

"""Private merchant defaults shared by local and Drive imports."""

import argparse
from contextlib import closing, contextmanager
import os
from pathlib import Path
import re
import sqlite3

from budget_env import PROJECT_ROOT


DATABASE = Path.home() / ".local/share/budget-handler/merchants.sqlite3"


def merchant_key(description):
    name = " ".join(description.upper().split())
    name = re.sub(r"^(?:SP |(?:SQ|PAYPAL) *\* *)", "", name)
    name = re.sub(r"\s+(?:#\s*\d+|\d{4,})$", "", name).strip()
    if not any(c.isalpha() for c in name) or name in {
        "SP", "SQ", "PAYPAL", "TRANSFER", "PAYMENT", "CHECK", "ATM", "DEPOSIT",
        "ONLINE TRANSFER", "AUTOMATIC PAYMENT", "DIRECT DEPOSIT",
    }:
        return ""
    return name


@contextmanager
def database():
    if DATABASE.resolve().is_relative_to(PROJECT_ROOT.resolve()):
        raise ValueError("Merchant data must be stored outside the project.")
    DATABASE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(DATABASE, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if os.fstat(fd).st_mode & 0o077 or os.fstat(fd).st_nlink != 1:
            raise ValueError("Merchant database must be private (mode 600) and not hard-linked.")
    finally:
        os.close(fd)
    try:
        with closing(sqlite3.connect(DATABASE)) as conn, conn:
            conn.execute("CREATE TABLE IF NOT EXISTS merchants (name TEXT PRIMARY KEY, category TEXT NOT NULL)")
            yield conn
    except sqlite3.Error as error:
        raise ValueError(f"Merchant database error: {error}") from error


def mappings():
    if not DATABASE.exists():
        return {}
    with database() as conn:
        return dict(conn.execute("SELECT name, category FROM merchants ORDER BY name"))


def remember(name, category):
    with database() as conn:
        conn.execute("INSERT INTO merchants VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET category=excluded.category",
                     (name, category))


def apply_merchants(transactions, categories):
    defaults = mappings()
    matched = set()
    for tid, (row, _) in transactions.items():
        category = defaults.get(merchant_key(row[3]))
        if category in categories:
            transactions[tid] = (row, category)
            matched.add(tid)
    return matched


def main():
    parser = argparse.ArgumentParser(description="List remembered merchants or remove one by its displayed name.")
    parser.add_argument("--forget", metavar="NAME")
    args = parser.parse_args()
    if args.forget is None:
        for name, category in mappings().items():
            print(f"{name} -> {category}")
    else:
        with database() as conn:
            result = conn.execute("DELETE FROM merchants WHERE name = ?", (args.forget.strip().upper(),))
            print("Merchant removed." if result.rowcount else "No matching merchant.")


if __name__ == "__main__":
    main()

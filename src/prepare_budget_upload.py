"""Categorize normalized transactions and prepare a CSV for Google Sheets."""

import argparse
from collections import Counter
import csv
from datetime import date, datetime
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

from merchants import apply_merchants
from budget_env import PROJECT_ROOT
from combine_transactions import (
    DISCOVER_HEADER,
    OUTPUT_HEADER,
    PSECU_HEADER,
    discover_transaction,
    intermediate_path,
    psecu_transaction,
    read_transactions,
    write_transactions,
)


REVIEW_HEADER = (
    "transaction_id", "source", "transaction_date", "description", "amount",
    "source_category", "suggested_category",
)
DECISION_HEADER = ("transaction_id", "suggested_category")
UNCATEGORIZED = "Uncategorized"
COVERAGE_PATH = PROJECT_ROOT / ".budget" / "regex_coverage.csv"
DEFAULT_UPLOAD_PATH = Path("upload_ready.csv")
SUGGESTIONS_SUFFIX = ".suggested_rules.json"
REVIEW_SUFFIX = ".review.csv"
REVIEW_BATCH_SUFFIX = ".batch.csv"
DECISIONS_SUFFIX = ".decisions.csv"
UPLOAD_HEADER = (*OUTPUT_HEADER, "transaction_id", "evaluator", "explanation", "original_category")


def load_rules(path):
    """Compile rules in description, combined, then source-category priority."""
    with path.open(encoding="utf-8") as source:
        categories = json.load(source)
    if not isinstance(categories, dict) or UNCATEGORIZED not in categories:
        raise ValueError(f"{path}: expected a category map with {UNCATEGORIZED!r}")

    tiers = ([], [], [])
    for category, entries in categories.items():
        if not isinstance(entries, list):
            raise ValueError(f"{path}: expected a list of rules for {category!r}")
        for index, entry in enumerate(entries, 1):
            location = f"{path}: {category!r}, rule {index}"
            tier, rule = compile_rule(category, entry, location)
            tiers[tier].append(rule)
    return categories, tiers


def compile_rule(category, entry, location):
    if isinstance(entry, str):
        entry = {"description": entry}
    if not isinstance(entry, dict) or entry.keys() - {"description", "original_category", "source"}:
        raise ValueError(f"{location}: expected a description regex or a rule object")
    if any(not isinstance(value, str) or not value.strip() for value in entry.values()):
        raise ValueError(f"{location}: rule values must be nonempty strings")
    description = entry.get("description")
    original_category = entry.get("original_category")
    source = entry.get("source")
    if source is not None and source not in ("Discover", "PSECU"):
        raise ValueError(f"{location}: source must be Discover or PSECU")
    if original_category is None and description is None:
        raise ValueError(f"{location}: include description or original_category")
    if description is None and source is None:
        raise ValueError(f"{location}: an original-category-only rule requires a source")

    tier = 0 if original_category is None else (1 if description is not None else 2)
    try:
        description_regex = re.compile(description) if description is not None else None
        category_regex = re.compile(original_category) if original_category is not None else None
    except re.error as error:
        raise ValueError(f"{location}: invalid regex: {error}") from error
    return tier, (category, source, description_regex, category_regex)


def rule_matches(row, rule):
    source, _, _, description, original_category, *_ = row
    _, rule_source, description_regex, category_regex = rule
    return (
        (rule_source is None or rule_source == source)
        and (description_regex is None or description_regex.search(description) is not None)
        and (category_regex is None or category_regex.fullmatch(original_category.strip()) is not None)
    )


def match_category(row, tiers):
    for tier in tiers:
        matches = {rule[0] for rule in tier if rule_matches(row, rule)}
        if matches:
            return next(iter(matches)) if len(matches) == 1 else None
    return None


def simulate_rule_match(transaction_id, row, current_category, rules, tier, candidate):
    category = candidate[0]
    with_candidate = list(rules)
    with_candidate[tier] = [*rules[tier], candidate]
    return {
        "transaction_id": transaction_id,
        "source": row[0],
        "description": row[3],
        "original_category": row[4],
        "current_category": current_category,
        "current_regex_category": match_category(row, rules),
        "resulting_regex_category": match_category(row, with_candidate),
        "assignment_disagrees": current_category != category,
        "same_tier_conflicts": sorted({
            rule[0] for rule in rules[tier] if rule[0] != category and rule_matches(row, rule)
        }),
    }


def review_rule_suggestions(suggestions, transactions, assignments, rules):
    candidates = {}
    for transaction_id, category, proposal, explanation in suggestions:
        key = category, json.dumps(proposal, sort_keys=True)
        candidates.setdefault(key, {})[transaction_id] = explanation

    for (category, proposal_json), origins in candidates.items():
        proposal = json.loads(proposal_json)
        report = {
            "category": category,
            "suggested_by": list(origins),
            "explanations": origins,
            "matches": [],
        }
        try:
            if not isinstance(proposal, dict) or not isinstance(proposal.get("description"), str):
                raise ValueError("A proposed rule requires a description regex")
            rule_entry = {field: value for field, value in proposal.items() if value is not None}
            report["rule"] = rule_entry
            tier, candidate = compile_rule(category, rule_entry, "suggested_rule")
        except ValueError as error:
            report.update(rule=proposal, error=str(error))
            yield report
            continue

        for transaction_id, (row, _) in transactions.items():
            if rule_matches(row, candidate):
                report["matches"].append(
                    simulate_rule_match(transaction_id, row, assignments[transaction_id], rules, tier, candidate)
                )
        matched_ids = {match["transaction_id"] for match in report["matches"]}
        report["unmatched_origins"] = sorted(set(origins) - matched_ids)
        yield report


def write_json(path, data):
    temporary_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary_path = Path(output.name)
            json.dump(data, output, ensure_ascii=False, indent=2)
            output.write("\n")
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def parse_month(value):
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
            date.fromisoformat(f"{value}-01")
            return value
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("use a valid month in YYYY-MM format")


def identify_transactions(rows):
    # Exports lack a transaction ID. Number identical rows within each export
    # so overlapping exports still preserve repeated transactions in one file.
    occurrences = Counter()
    for row in rows:
        source, transaction_date, posted, description, _, amount, card, balance, check, note = row
        fields = (
            source, transaction_date, posted, description, format(Decimal(amount).normalize(), "f"),
            card, balance, check, note,
        )
        occurrences[fields] += 1
        identity = json.dumps([fields, occurrences[fields]], ensure_ascii=False)
        yield hashlib.sha256(identity.encode("utf-8")).hexdigest(), row


def load_batch(discover_paths, psecu_paths, rules, month=None):
    transactions = {}
    sources = (
        (discover_paths, DISCOVER_HEADER, discover_transaction),
        (psecu_paths, PSECU_HEADER, psecu_transaction),
    )
    for paths, header, convert in sources:
        for path in paths:
            rows = read_transactions(path, header, convert)
            if month is not None:
                rows = (row for row in rows if row[1][:7] == month)
            for transaction_id, row in identify_transactions(rows):
                if transaction_id not in transactions:
                    transactions[transaction_id] = (row, match_category(row, rules))
    return transactions


def load_decisions(path, pending, categories):
    decisions = {}
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        if tuple(reader.fieldnames or ()) not in (DECISION_HEADER, REVIEW_HEADER):
            raise ValueError(f"{path}: expected the review columns or {', '.join(DECISION_HEADER)}")
        for row in reader:
            transaction_id = row["transaction_id"]
            category = (row["suggested_category"] or "").strip()
            if None in row or not transaction_id or transaction_id in decisions:
                raise ValueError(f"{path}, line {reader.line_num}: invalid or duplicate transaction ID")
            if category not in categories:
                raise ValueError(f"{path}, line {reader.line_num}: choose a category from the rules map")
            decisions[transaction_id] = category
    if missing := pending.keys() - decisions.keys():
        raise ValueError(f"{path}: missing category decisions for {len(missing)} transaction(s)")
    return decisions


def unresolved_transactions(transactions):
    return {
        transaction_id: row for transaction_id, (row, category) in transactions.items()
        if category is None
    }


def record_regex_coverage(source, month, total, unresolved):
    """Count only the rules in effect before review, once per batch."""
    COVERAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    with COVERAGE_PATH.open("a", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        if stream.tell() == 0:
            writer.writerow(["timestamp", "source", "month", "total", "regex_matched", "unmatched"])
        writer.writerow([datetime.now().astimezone().isoformat(), source, month or "all",
                         total, total - unresolved, unresolved])


def regex_coverage(total, unresolved):
    if not total:
        return "Regex coverage: 0/0 (no transactions)."
    matched = total - unresolved
    return f"Regex coverage: {matched}/{total} ({matched / total:.1%})."


def write_upload_csv(output, transactions, decisions, categories, rules_path, merchant_ids=()):
    upload = []
    changed = Counter()
    for transaction_id, (row, category) in transactions.items():
        evaluator = "MERCHANT" if transaction_id in merchant_ids else "REGEX"
        if transaction_id in decisions:
            evaluator = "MANUAL"
            category = decisions[transaction_id]
        if category not in categories:
            raise ValueError(
                f"transaction {transaction_id}: final category {category!r} is not in {rules_path}"
            )
        if category != row[4]:
            changed[evaluator] += 1
        upload.append((*row[:4], category, *row[5:], transaction_id, evaluator, "", row[4]))

    suggestions_path = intermediate_path(output.with_suffix(SUGGESTIONS_SUFFIX))
    suggestions_path.parent.mkdir(mode=0o700, exist_ok=True)
    write_json(suggestions_path, [])
    upload.sort(key=lambda row: row[1])
    write_transactions(output, upload, UPLOAD_HEADER)
    print(f"Wrote {len(upload)} transactions. Changed {sum(changed.values())} categories "
          f"(REGEX: {changed['REGEX']}, MERCHANT: {changed['MERCHANT']}, MANUAL: {changed['MANUAL']}).")
    return upload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--discover", nargs="+", type=Path, default=[])
    parser.add_argument("--psecu", nargs="+", type=Path, default=[])
    parser.add_argument("--from-drive", action="store_true", help="discover source CSVs in the configured Drive inbox")
    parser.add_argument("--month", type=parse_month, metavar="YYYY-MM",
                        help="keep transactions whose transaction date falls in this month")
    parser.add_argument("--rules", type=Path, default=PROJECT_ROOT / "category_rules.json",
                        help="JSON category map with description regexes or rule objects")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--interactive", action="store_true", help="parse, review unresolved rows, and offer to upload to Google Sheets")
    mode.add_argument("--review-only", action="store_true", help="write unresolved rows for manual review")
    mode.add_argument("--decisions", type=Path, help="use a completed review CSV for unresolved rows")
    parser.add_argument("-o", "--output", type=Path,
                        help=f"categorized CSV (default: {DEFAULT_UPLOAD_PATH}) or review CSV")
    args = parser.parse_args()
    if args.from_drive:
        if not args.interactive or args.month is None:
            parser.error("--from-drive requires --interactive and --month YYYY-MM")
        if args.discover or args.psecu:
            parser.error("--from-drive cannot be combined with local CSV paths")
        drive_script = Path(__file__).resolve().with_name("drive_budget_import.py")
        try:
            result = subprocess.run(
                ["uv", "run", "--script", str(drive_script), "--month", args.month,
                 "--rules", str(args.rules), "--output", str(args.output or DEFAULT_UPLOAD_PATH)]
            )
        except OSError as error:
            parser.exit(1, f"{parser.prog}: could not start the Drive workflow with uv: {error}\n")
        return result.returncode
    if not (args.discover or args.psecu):
        parser.error("provide at least one Discover or PSECU export")
    if args.output is None:
        if args.review_only:
            parser.error("--review-only requires --output")
        args.output = DEFAULT_UPLOAD_PATH
    suggestions_path = intermediate_path(args.output.with_suffix(SUGGESTIONS_SUFFIX))
    inputs = [*args.discover, *args.psecu, args.rules, PROJECT_ROOT / "category_prompt.txt", PROJECT_ROOT / ".env"]
    if args.decisions is not None:
        inputs.append(args.decisions)
    try:
        categories, rules = load_rules(args.rules)
        transactions = load_batch(args.discover, args.psecu, rules, month=args.month)
        pending = unresolved_transactions(transactions)
        total = len(transactions)
        record_regex_coverage("local", args.month, total, len(pending))
        coverage = regex_coverage(total, len(pending))
        merchant_ids = apply_merchants(transactions, categories)
        pending = unresolved_transactions(transactions)
        if args.interactive:
            decisions_path = intermediate_path(args.output.with_suffix(REVIEW_SUFFIX)).with_suffix(DECISIONS_SUFFIX)
            if decisions_path.is_file() and not pending:
                args.decisions = decisions_path
        review_path = None
        if args.review_only:
            review_path = args.output
        elif pending and args.decisions is None:
            review_path = intermediate_path(args.output.with_suffix(REVIEW_SUFFIX))

        if review_path is not None:
            batch_path = review_path.with_suffix(REVIEW_BATCH_SUFFIX)
            outputs = [review_path, batch_path]
            if args.interactive:
                decisions_path = review_path.with_suffix(DECISIONS_SUFFIX)
                outputs.extend((args.output, suggestions_path, decisions_path))
        else:
            outputs = [args.output, suggestions_path]
        paths = [path.resolve() for path in outputs]
        if len(set(paths)) != len(paths) or set(paths) & {path.resolve() for path in inputs}:
            parser.error("outputs must differ from one another and from every input file")

        if review_path is not None:
            review = (
                (transaction_id, row[0], row[1], row[3], row[5], row[4], "")
                for transaction_id, row in pending.items()
            )
            batch = (
                (*row[:4], category or "", *row[5:], transaction_id,
                 "MERCHANT" if transaction_id in merchant_ids else "REGEX" if category is not None else "", "", row[4])
                for transaction_id, (row, category) in transactions.items()
            )
            review_path.parent.mkdir(mode=0o700, exist_ok=True)
            write_transactions(batch_path, batch, UPLOAD_HEADER)
            write_transactions(review_path, review, REVIEW_HEADER)
            print(f"Wrote {len(pending)} of {total} transactions for review to {review_path}.")
            if not args.interactive:
                print(coverage)
                return

            from review_suggested_rules import review_queue

            try:
                complete = review_queue(review_path, args.rules, None, standalone=False)
            except (EOFError, KeyboardInterrupt):
                print()
                complete = False
            if not complete:
                print("Review paused. Saved work was retained. Rerun with --interactive to continue.")
                print(coverage)
                return

            categories, rules = load_rules(args.rules)
            transactions = load_batch(args.discover, args.psecu, rules, month=args.month)
            pending = unresolved_transactions(transactions)
            coverage = regex_coverage(len(transactions), len(pending))
            merchant_ids = apply_merchants(transactions, categories)
            pending = unresolved_transactions(transactions)
            if pending and not decisions_path.is_file():
                raise ValueError("some transactions still need decisions. Rerun with --interactive.")
            if decisions_path.is_file():
                args.decisions = decisions_path

        decisions = load_decisions(args.decisions, pending, categories) if args.decisions else {}
        write_upload_csv(args.output, transactions, decisions, categories, args.rules, merchant_ids)
        if args.interactive:
            print(f"Upload CSV ready at {args.output}. Checking Google Sheets for duplicates.", flush=True)
            try:
                subprocess.run(
                    ["uv", "run", "--script", str(Path(__file__).resolve().with_name("upload_budget_to_sheets.py")),
                     "--input", str(args.output.resolve()), "--confirm"],
                    check=True,
                )
            except (OSError, subprocess.CalledProcessError) as error:
                print(coverage)
                raise ValueError(f"Google Sheets upload did not complete. The CSV is saved at {args.output}. "
                                 f"Rerun with --interactive to recheck transaction IDs. ({error})") from error
        print(coverage)
    except (OSError, ValueError, csv.Error, re.error) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())

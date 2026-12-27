"""Walk through agent-suggested budget rules before adding them to the rule map."""

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import re
import sys

from merchants import mappings, merchant_key, remember
from budget_env import PROJECT_ROOT
from combine_transactions import INTERMEDIATE_DIRECTORY, intermediate_path, write_transactions
from suggest_budget_category import suggest_category

from prepare_budget_upload import (
    DECISION_HEADER,
    DECISIONS_SUFFIX,
    DEFAULT_UPLOAD_PATH,
    REVIEW_BATCH_SUFFIX,
    REVIEW_SUFFIX,
    SUGGESTIONS_SUFFIX,
    compile_rule,
    load_rules,
    match_category,
    review_rule_suggestions,
    rule_matches,
    simulate_rule_match,
    write_json,
)


def example_rules():
    tier, existing = compile_rule("Entertainment", r"^BLUEBIRD TICKETS\b", "example")
    rules = ([], [], [])
    rules[tier].append(existing)
    return rules


def example_batch(rules):
    """Build a realistic report and its made-up upload rows."""
    fixtures = (
        ("example-1", "MAPLE MARKET 124", "Grocery Stores"),
        ("example-2", "MAPLE MARKET 567", "Grocery Stores"),
        ("example-3", "BLUEBIRD CAFE", "Dining"),
        ("example-4", "BLUEBIRD TICKETS", "Entertainment"),
    )
    transactions, assignments = {}, {}
    for transaction_id, description, category in fixtures:
        row = ("Discover", "", "", description, "Other")
        transactions[transaction_id] = (row, match_category(row, rules))
        assignments[transaction_id] = category
    suggestions = [
        ("example-1", "Grocery Stores",
         {"description": r"^MAPLE MARKET\s+\d+\b", "source": "Discover"},
         "Maple Market and its store number identify a grocery merchant."),
        ("example-3", "Dining", {"description": r"^BLUEBIRD\b"},
         "The word CAFE indicates a meal purchase."),
        ("example-3", "Dining", {"description": "["},
         "The word CAFE indicates a meal purchase."),
    ]
    report = list(review_rule_suggestions(suggestions, transactions, assignments, rules))
    rows = {transaction_id: (row, assignments[transaction_id])
            for transaction_id, (row, _) in transactions.items()}
    return report, rows


def load_report(path):
    with path.open(encoding="utf-8") as source:
        report = json.load(source)
    if not isinstance(report, list) or any(
        not isinstance(entry, dict) or not {"category", "rule", "suggested_by", "matches"} <= entry.keys()
        for entry in report
    ):
        raise ValueError("Expected a suggested-rules JSON report from prepare_budget_upload.py.")
    return report


def load_upload(path):
    required = {"transaction_id", "source", "description", "original_category", "category"}
    rows, explanations = {}, {}
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, strict=True)
        missing = required - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{path}: missing columns {', '.join(sorted(missing))}. "
                             "Generate an upload CSV with the current classifier.")
        for record in reader:
            transaction_id = record["transaction_id"]
            if None in record or any(record[name] is None for name in required):
                raise ValueError(f"{path}, line {reader.line_num}: incomplete upload row")
            if not transaction_id or transaction_id in rows:
                raise ValueError(f"{path}, line {reader.line_num}: missing or duplicate transaction ID")
            row = (record["source"], record.get("transaction_date", ""), "", record["description"], record["original_category"])
            rows[transaction_id] = (row, record["category"])
            if record.get("evaluator") == "AGENT" and record.get("explanation"):
                explanations[transaction_id] = record["explanation"]
    return rows, explanations


def simulate_category(candidate, category, rules, upload_rows):
    tier, rule = compile_rule(category, candidate["rule"], "suggested rule")
    return [
        simulate_rule_match(transaction_id, row, current_category, rules, tier, rule)
        for transaction_id, (row, current_category) in upload_rows.items()
        if rule_matches(row, rule)
    ]


def show_candidate(candidate, index, total, category, matches=None):
    proposed_category = candidate["category"]
    category_changed = category != proposed_category
    matches = candidate["matches"] if matches is None else matches
    print(f"\nRule {index} of {total} → {ascii(category)}")
    if category_changed:
        print(f"Original suggestion: {ascii(proposed_category)}")
        print("Conflict check rerun with the manually selected category.")
    print(json.dumps(candidate["rule"], indent=2))
    print(f"Suggested by {len(candidate['suggested_by'])} transaction(s). Matches {len(matches)} in this batch.")
    descriptions = {match["transaction_id"]: match["description"] for match in matches}
    explanations = candidate.get("explanations", {})
    for transaction_id in candidate["suggested_by"]:
        if explanation := explanations.get(transaction_id):
            label = descriptions.get(transaction_id, transaction_id)
            print(f"Agent explanation for {ascii(label)}: {ascii(explanation)}")
    if error := candidate.get("error"):
        print(f"Invalid rule: {ascii(error)}")
        return "Reject or defer this rule."

    for match in matches:
        current = ascii(match["current_category"])
        existing = ascii(match["current_regex_category"]) if match["current_regex_category"] is not None else "none"
        resulting = ascii(match["resulting_regex_category"]) if match["resulting_regex_category"] is not None else "unresolved"
        print(f"  {ascii(match['description'])}")
        print(f"    Current: {current} | Existing regex: {existing} | With proposal: {resulting}")
        if match["assignment_disagrees"]:
            print("    The selected category differs from the current assignment.")
        if conflicts := match["same_tier_conflicts"]:
            print(f"    Conflicting regex categories: {ascii(conflicts)}")
    if set(candidate["suggested_by"]) - descriptions.keys():
        return "Defer or reject. The rule misses a transaction that prompted it."
    if not matches:
        return "Defer. There are no matches in this batch."
    if any(match["assignment_disagrees"] or match["same_tier_conflicts"] for match in matches):
        return "Defer or reject. Narrow the rule and check its matches again."
    if all(match["current_regex_category"] == category for match in matches):
        return "Defer. Existing rules already produce this category for every match in the batch."
    if any(match["resulting_regex_category"] != category for match in matches):
        return "Defer. Rule priority prevents the proposal from assigning every match."
    return "Consider approving if the pattern is narrow and the assignments make sense."


def category_matches(categories, query):
    key = query.strip().casefold()
    if not key:
        return []
    if key.isascii() and key.isdecimal():
        if len(key) <= len(str(len(categories))) and 1 <= int(key) <= len(categories):
            return [categories[int(key) - 1]]
        return []
    matches = [name for name in categories if name.casefold().startswith(key)]
    exact = [name for name in matches if name.casefold() == key]
    return exact or matches


def category_input(categories):
    prompt = "Category name or number (Enter to keep current): "
    if not (sys.stdin.isatty() and sys.stdout.isatty()) or sys.platform == "win32":
        return input(prompt)

    import shutil
    import termios
    import tty

    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    query = ""
    try:
        tty.setcbreak(fd, termios.TCSANOW)
        while True:
            matches = category_matches(categories, query)
            preview = " | ".join(matches[:3]) or "No match"
            if len(matches) > 3:
                preview += f" (+{len(matches) - 3})"
            line = f"Category: {query} -> {preview}" if query else prompt
            width = max(1, (shutil.get_terminal_size().columns or 80) - 1)
            print("\r\033[2K" + line[:width], end="", flush=True)
            char = sys.stdin.read(1)
            if char in ("", "\x04"):
                raise EOFError
            if char in ("\r", "\n"):
                return query
            if char in ("\x7f", "\b"):
                query = query[:-1]
            elif char == "\x15":
                query = ""
            elif char.isprintable():
                query += char
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, original)
        print()


def choose_category(categories, current_category):
    print("\nAllowed categories:")
    for index, category in enumerate(categories, 1):
        marker = " (selected)" if category == current_category else ""
        print(f"  {index}. {category}{marker}")
    while True:
        choice = category_input(categories).strip()
        if not choice:
            return current_category
        matches = category_matches(categories, choice)
        if len(matches) == 1:
            return matches[0]
        if matches:
            print("Type more of the name or use a number:", ", ".join(matches))
        else:
            print("No match. Choose a name or number from the list.")


def review_queue(path, rules_path, model, *, standalone=True):
    categories, rules = load_rules(rules_path)
    batch_path = path.with_suffix(REVIEW_BATCH_SUFFIX)
    rows, _ = load_upload(batch_path)
    with path.open(encoding="utf-8-sig", newline="") as file:
        queue = [record["transaction_id"] for record in csv.DictReader(file, strict=True)]
    if len(set(queue)) != len(queue) or any(transaction_id not in rows for transaction_id in queue):
        raise ValueError("Review queue IDs do not match the batch snapshot. Rerun the parser.")
    decisions_path = path.with_suffix(DECISIONS_SUFFIX)
    decisions = {}
    if decisions_path.is_file():
        with decisions_path.open(encoding="utf-8-sig", newline="") as file:
            for record in csv.DictReader(file, strict=True):
                transaction_id, category = (record[name] for name in DECISION_HEADER)
                if transaction_id in rows and category in categories:
                    decisions[transaction_id] = category
                    rows[transaction_id] = (rows[transaction_id][0], category)

    def save_decision(transaction_id, category):
        write_transactions(decisions_path, decisions.items(), DECISION_HEADER)
        print(f"Saved one-time category to {decisions_path}.")

    complete = review_transactions(rows, queue, categories, rules, rules_path, model, decisions, save_decision)
    if complete and standalone:
        print("Rerun the parser to produce the upload CSV.")
        if decisions:
            print(f"Include --decisions {decisions_path} to use the one-time categories.")
    return complete


def review_transactions(rows, queue, categories, rules, rules_path, model, decisions, save_decision):
    reviewed = 0
    defaults = mappings()

    def resolved(tid):
        row = rows[tid][0]
        return (tid in decisions or defaults.get(merchant_key(row[3])) in categories
                or match_category(row, rules) is not None)

    for transaction_id in queue:
        row, _ = rows[transaction_id]
        if resolved(transaction_id):
            continue
        source, date, _, description, original_category = row[:5]
        print(f"\n{ascii(description)} | {source} | {date} | Bank category: {ascii(original_category)}")
        selected, suggestion, explanation = None, None, ""
        while True:
            if selected:
                print(f"Selected category: {ascii(selected)}")
            actions = "[c]ategory, [m]anual once, [r]emember merchant, [e]xact rule, [p]refix rule, [g]et agent help"
            if suggestion is not None:
                actions += ", [s]ee agent rule"
            action = input(f"{actions}, [d]efer, [q]uit: ").strip().lower()
            if action == "q":
                return False
            if action in ("", "d"):
                break
            if action == "c":
                selected = choose_category(list(categories), selected)
                continue
            if action == "g":
                try:
                    selected, explanation, suggestion = suggest_category(row, categories, model)
                    print(f"Agent suggested {ascii(selected)}")
                    for line in explanation.splitlines():
                        print("  " + "".join(c for c in line if c.isprintable()))
                    if suggestion is None:
                        print("The agent returned no reusable regex.")
                except (OSError, ValueError) as error:
                    print(f"Could not get agent help: {error}")
                continue
            if action not in ("m", "r", "e", "p", "s") or (action == "s" and suggestion is None):
                print("Choose one of the displayed letters.")
                continue
            if selected is None:
                selected = choose_category(list(categories), selected)
                if selected is None:
                    continue
            if action == "r":
                key = merchant_key(description)
                if not key or selected == "Uncategorized":
                    print("Choose a specific merchant and category, or use a one-time decision.")
                    continue
                print(f"Remember {ascii(key)} as {ascii(selected)} across both banks?")
                affected = []
                for tid, (other, previous) in rows.items():
                    if tid not in decisions and merchant_key(other[3]) == key:
                        affected.append(tid)
                        print(f"  {other[0]} {other[1]} {ascii(other[3])} (was {ascii(previous)})")
                print("This overrides regex matches. Use manual once for mixed purchases.")
                if input(f"Apply to {len(affected)} row(s) and future matches? [y/N]: ").strip().lower() != "y":
                    continue
                remember(key, selected)
                defaults[key] = selected
                for tid in affected:
                    rows[tid] = (rows[tid][0], selected)
                print("Remembered merchant locally.")
                reviewed += 1
                break
            if action == "m":
                decisions[transaction_id] = selected
                rows[transaction_id] = (row, selected)
                save_decision(transaction_id, selected)
                reviewed += 1
                break
            if action == "s":
                if not isinstance(suggestion, dict):
                    print("The agent did not return a valid rule object.")
                    continue
                rule = {key: value for key, value in suggestion.items() if value is not None}
            elif action == "e":
                rule = {"description": rf"(?i)^{re.escape(description)}$", "source": source}
            else:
                prefix = input("Merchant prefix from this description: ").strip()
                if not prefix or not description.casefold().startswith(prefix.casefold()):
                    print("Enter a nonempty prefix from the transaction description.")
                    continue
                boundary = r"(?=$|[^\w])"
                if re.match(r"[0-9]+" + boundary, description[len(prefix):]):
                    # Some merchants append a numeric reference with no separator.
                    boundary = rf"(?=$|[^\w]|[0-9]+{boundary})"
                rule = {"description": rf"(?i)^{re.escape(prefix)}{boundary}", "source": source}
            candidate = {
                "category": selected, "rule": rule, "suggested_by": [transaction_id],
                "matches": [], "explanations": {transaction_id: explanation},
            }
            try:
                tier, compiled = compile_rule(selected, rule, "proposed rule")
                matches = simulate_category(candidate, selected, rules, rows)
            except ValueError as error:
                print(error)
                continue
            print(show_candidate(candidate, 1, 1, selected, matches))
            if not any(match["transaction_id"] == transaction_id and match["resulting_regex_category"] == selected
                       for match in matches):
                print("This rule does not resolve the selected transaction. Try a different rule or categorize it once.")
                continue
            if input("Save this rule to the rules file? [y/N]: ").strip().lower() != "y":
                continue
            categories[selected].append(rule)
            write_json(rules_path.resolve(), categories)
            rules[tier].append(compiled)
            print(f"Saved rule under {ascii(selected)}.")
            reviewed += 1
            break

    outstanding = sum(
        not resolved(transaction_id)
        for transaction_id in queue
    )
    print(f"Reviewed {reviewed} transaction(s) this session. {outstanding} still unresolved.")
    return outstanding == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_report = intermediate_path(DEFAULT_UPLOAD_PATH.with_suffix(SUGGESTIONS_SUFFIX))
    parser.add_argument("report", nargs="?", type=Path, help=f"suggested-rules report (default: {default_report})")
    parser.add_argument("--examples", action="store_true", help="walk through fictional examples without saving rules")
    parser.add_argument("--rules", type=Path, default=PROJECT_ROOT / "category_rules.json",
                        help="category rules file used by the classifier")
    parser.add_argument("--upload", type=Path, help="upload CSV paired with the suggestions report")
    parser.add_argument("--review", type=Path, help="unresolved transaction CSV from the parser")
    parser.add_argument("--model", help="override OPENAI_MODEL when requesting agent help")
    args = parser.parse_args()
    if args.examples and (args.report is not None or args.upload is not None or args.review is not None):
        parser.error("choose --examples or supply review files")
    if args.review is not None and (args.report is not None or args.upload is not None):
        parser.error("choose --review or supply suggestion report files")
    default_queue = intermediate_path(DEFAULT_UPLOAD_PATH.with_suffix(REVIEW_SUFFIX))
    queue = args.review
    if queue is None and not args.examples and not args.report and not args.upload and default_queue.is_file():
        queue = default_queue
    if queue is not None:
        try:
            review_queue(queue, args.rules, args.model)
        except (EOFError, KeyboardInterrupt):
            print("\nReview ended. Saved decisions and rules were retained.")
        except (OSError, ValueError, KeyError, csv.Error) as error:
            parser.exit(1, f"{parser.prog}: {error}\n")
        return
    report_path = args.report or default_report
    try:
        categories, rules = load_rules(args.rules)
        if args.examples:
            rules = example_rules()
            report, upload_rows = example_batch(rules)
        else:
            report = load_report(report_path)
            upload_directory = report_path.parent
            if upload_directory.name == INTERMEDIATE_DIRECTORY:
                upload_directory = upload_directory.parent
            upload_path = args.upload or upload_directory / (
                report_path.name.removesuffix(SUGGESTIONS_SUFFIX) + ".csv"
            )
            upload_rows, explanations = load_upload(upload_path)
            for entry in report:
                if set(entry["suggested_by"]) - upload_rows.keys():
                    raise ValueError(f"{report_path}: suggestion IDs do not match {upload_path}")
                entry.setdefault("explanations", explanations)
        category_names = list(categories)
    except (OSError, ValueError, csv.Error) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    if not report:
        print("There are no suggested rules to review.")
        return

    print("Reviewing fictional examples." if args.examples else f"Reviewing {report_path}")
    if not args.examples:
        print(f"Checking conflicts against {upload_path}.")
        print(f"Approving a rule saves it immediately to {args.rules}.")
    print("Approve rules that reliably identify the category, reject misleading ones, or defer uncertain ones.")
    decisions = Counter()
    approved = {}
    saved = 0
    for index, candidate in enumerate(report, 1):
        category = candidate["category"]
        matches = None
        if not candidate.get("error"):
            matches = simulate_category(candidate, category, rules, upload_rows)
        print(show_candidate(candidate, index, len(report), category, matches))
        options = {"r": "rejected", "d": "deferred"}
        if not candidate.get("error"):
            options["a"] = "approved"
        while True:
            can_change = not candidate.get("error")
            choices = "[a]pprove, " if can_change and category in categories else ""
            if can_change:
                choices += "[c]hange category, "
            try:
                choice = input(f"{choices}[r]eject, [d]efer (default), [q]uit: ").strip().lower() or "d"
                if choice == "c" and can_change:
                    selected = choose_category(category_names, category)
                    if selected != category:
                        try:
                            matches = simulate_category(candidate, selected, rules, upload_rows)
                        except ValueError as error:
                            print(error)
                            continue
                        category = selected
                        print(show_candidate(candidate, index, len(report), category, matches))
                    continue
                if choice == "a" and category not in categories:
                    print("Choose an allowed category before approving this rule.")
                    continue
            except (EOFError, KeyboardInterrupt):
                print()
                choice = "q"
            if choice in options or choice == "q":
                break
            print("Choose one of the displayed letters.")
        if choice == "q":
            break
        if choice == "a":
            try:
                tier, compiled = compile_rule(category, candidate["rule"], "approved rule")
                if args.examples:
                    approved.setdefault(category, []).append(candidate["rule"])
                    rules[tier].append(compiled)
                elif compiled in rules[tier]:
                    print("This rule is already in the category.")
                else:
                    categories[category].append(candidate["rule"])
                    write_json(args.rules.resolve(), categories)
                    rules[tier].append(compiled)
                    saved += 1
                    print(f"Saved rule under {ascii(category)}.")
            except (OSError, ValueError) as error:
                parser.exit(1, f"{parser.prog}: could not save rule: {error}\n")
        decisions[options[choice]] += 1

    print(f"\nApproved: {decisions['approved']} | Rejected: {decisions['rejected']} | "
          f"Deferred: {decisions['deferred']} | Unreviewed: {len(report) - sum(decisions.values())}")
    if args.examples:
        if approved:
            print("Approved example rules:")
            print(json.dumps(approved, indent=2))
        print("The rules file was not changed.")
    else:
        print(f"Saved {saved} new rule(s) to {args.rules}.")


if __name__ == "__main__":
    main()

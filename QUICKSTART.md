# Quickstart

Run this command from the budget project directory.

```sh
python3 src/prepare_budget_upload.py --interactive \
  --discover discover-sample/*.csv \
  --psecu psecu-sample/*.csv
```

Replace the paths with your current bank exports. Omit a source flag if you only have exports from the other bank. Add `--month YYYY-MM` to restrict the run to one month by transaction date.

## Start from Google Drive

Once the [Drive inbox is configured](README.md#import-from-a-google-drive-inbox), drop the original CSVs into the matching Discover and PSECU subfolders. Run the following command.

```sh
make month      # Current month
make month 10   # October of the current year
```

For a prior year, pass the full period to the parser, such as `python3 src/prepare_budget_upload.py --from-drive --interactive --month 2025-10`. Rerun the same command to resume review or recheck a previous upload.

## Review unresolved rows

| Key | Action |
| --- | --- |
| `c` | Choose a category |
| `r` | Remember a merchant category locally after previewing matches |
| `m` | Save a one-time category for this transaction |
| `e` / `p` | Preview an exact-description or merchant-prefix rule. Enter `y` at the rule prompt to save it. |
| `g` | Ask the agent for help with this transaction. If it suggests a rule, press `s` to preview it. |
| `d` / `q` | Defer the row or quit review. Rerun the same command to resume. |

The parser skips the review prompts if the saved rules or decisions already resolve the batch. Local review CSVs go in the Git-ignored `intermediate/` directory.

## Remember a merchant

Press `r`, choose a category if needed, and check the normalized name and affected rows. Only `y` saves the mapping. For example, `SP MAPLE CAFE` and `Maple Cafe #54` both match `MAPLE CAFE`. The match applies across Discover and PSECU, including other rows in this batch. Use `m` for stores where you buy different kinds of things.

To list mappings or remove one using the name shown in the list, run these commands locally.

```sh
python3 src/merchants.py
python3 src/merchants.py --forget "MAPLE CAFE"
```

Rerun the import after removing a mapping. Rows without another match will return to review. These changes do not edit transactions already uploaded.

## Finish the upload

After review, the pipeline writes `upload_ready.csv` and checks the Google Sheet for transaction IDs already present. When it asks to append new rows, enter **`y`** to upload or press **Enter** to keep the CSV locally. If review stops with unresolved rows, the existing upload CSV stays in place.

See the [README](README.md) for credentials, local-only commands, and the spreadsheet layout.

### Choose a category by typing

During review, press `c` and Enter. Start typing a category name to see matches in the terminal. For example, `auto` shows both Auto Fuel and Auto Service. Type `auto f` and press Enter to select Auto Fuel. Capitalization doesn't matter. Backspace edits your search, and Enter on an empty prompt keeps the current selection. Category numbers still work.

Use `m` to save the selection once. If you start with `m` and have no selection yet, confirming the category saves it immediately.

### Track regex coverage

Each local or Drive run appends one row to `.budget/regex_coverage.csv` after matching, before review. It records local time with UTC offset, source, month (or `all`), total transactions, regex matches and unmatched transactions. Saved manual decisions do not count as matches. Rules added during review affect the next run. Compare reruns of the same batch to measure improvement. The file stays local and is ignored by Git.

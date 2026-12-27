# Budget transaction pipeline

Turn Discover and PSECU transaction exports into a categorized CSV and append new transactions to the project's Google Sheet. Start with the [Quickstart](QUICKSTART.md) for the day-to-day command.

## Setup

- Use Python 3.11 or newer. Install `uv` and make it available on your Terminal PATH if you plan to check or upload to Google Sheets. The uploader declares its Python dependencies for `uv`.
- Put Discover and PSECU exports in separate folders. The command takes one or more CSV paths through `--discover` and `--psecu`. You can supply either source on its own.
- For Google Sheets, enable the Sheets API in the service account's Google Cloud project. Give the service account Editor access to the specific budget spreadsheet. Keep its JSON key at `~/.config/gdrive-mcp/service-account.json` with permissions `600`. The uploader targets the `Transactions` tab of the spreadsheet selected by `BUDGET_FOLDER_ID` and `BUDGET_SPREADSHEET_NAME` in `.env`. Set `BUDGET_TEMPLATE_ID` in `.env` to the spreadsheet ID of **Budgeting Template** (between `/d/` and `/edit` in its URL). Uploads require this setting to prevent writing to the template. The Codex MCP connection stays read-only.
- Agent help is optional. To configure it, create a local `.env` file if you don't already have one. Set `OPENAI_API_KEY` and optionally `OPENAI_MODEL`. The default is `gpt-5.4-mini`. A model override must support Responses API web search and structured outputs. Shell environment variables override `.env`. Only the reviewer's explicit `g` action calls the agent, sending the current transaction's description, source, date, and original category. The prompt asks the agent to research a public merchant’s products or services, with up to two web tool calls. Review shows a supporting link when it matches a returned search source and flags missing evidence.

Keep bank exports, generated CSVs, suggestion reports, and credentials out of Git. The real `.env` is gitignored.

## How the pipeline works

1. **Parse.** Python normalizes both exports, creates stable transaction IDs, and removes matching duplicates across supplied exports. It applies saved rules and reports regex coverage as a count and percentage.
2. **Review.** Unresolved transactions go into a review queue. You can save a one-time decision or approve a reusable rule after checking it against the full batch. Approved rules are saved to [`category_rules.json`](category_rules.json).
3. **Prepare and upload.** Once all rows are resolved, the interactive pipeline writes `upload_ready.csv`, sorted by transaction date. It checks the destination for existing transaction IDs and asks before appending new rows. Repeating an upload skips IDs already in the sheet.

### Rule precedence

| Priority | Rule format |
| --- | --- |
| 1 | Description regex, optionally scoped to a source |
| 2 | Description regex and original bank category, optionally scoped to a source |
| 3 | Source and original bank category |

An original-category regex matches the whole bank category label. If rules at the highest matching priority disagree, the row goes to review. The final CSV preserves the bank label in `original_category` and records `MERCHANT`, `REGEX` or `MANUAL` in `evaluator`. The reviewer can show an agent's explanation while you decide what to save.

### Working files

The default review and normalization files live in `intermediate/`, which Git ignores. If you specify a different directory for the final CSV, its review files go in an `intermediate/` subfolder there. An explicit `--review-only --output` path still controls where that review CSV and its batch preview are saved.

| File | Purpose |
| --- | --- |
| `upload_ready.csv` | Final categorized rows, including the transaction ID |
| `intermediate/upload_ready.review.csv` | Transactions the current regex rules couldn't resolve |
| `intermediate/upload_ready.review.batch.csv` | Full batch used to preview rule matches and conflicts |
| `intermediate/upload_ready.review.decisions.csv` | Saved one-time category decisions |
| `intermediate/transactions.csv` | Normalized output from the standalone combiner |
| `intermediate/upload_ready.suggested_rules.json` | Review report for proposed rules |
| [`category_prompt.txt`](category_prompt.txt) | Instructions for optional agent help |

## Import from a Google Drive inbox

1. Create a **Budget Imports** folder in Drive with two direct subfolders named **Discover** and **PSECU**. Give the service account Viewer access to the parent folder.
2. Set `BUDGET_IMPORTS_FOLDER_ID` in `.env` to the ID of the parent folder. Keep the destination settings and Editor access on the specific budget spreadsheet.
3. Drop the original export CSVs in the bank subfolders and run the command for the transaction month you want.

```sh
make month      # Current month
make month 10   # October of the current year
```

The Drive mode lists the files it uses, skips downloads for unchanged versions, and parses all dates in each new version before selecting the month. Files can remain in the inbox across runs. Keep exports there until you've imported all the months you need from them. A replacement file's current version is used on the next run. The pipeline never modifies or moves the inbox files.

The local ledger at `.budget/ledger.sqlite3` stores normalized transactions, source versions, saved one-time decisions, and confirmations of transactions seen in each destination sheet. It is ignored by Git. If review stops or you decline the upload, rerun the same command to continue. Approved regex rules are still stored in `category_rules.json`.

The uploader checks the selected month against the destination year in `Monthly Rollup!A1` and checks the live transaction IDs before asking to append. It reads back those IDs before recording confirmations and runs the rollup validator after a complete upload. If the append outcome is unclear, the next run checks the Sheet again before offering to upload missing IDs. Use one uploader at a time across devices.

Run the Drive workflow tests with mocked Google services.

```sh
PYTHONPATH=src uv run --with google-api-python-client --with google-auth python -m unittest discover -s tests
```

## Select a transaction month

Pass `--month YYYY-MM` to include only rows whose transaction date is in that month. If an export is filtered by posted date, include the adjacent posted-date export when necessary to capture purchases that posted after month-end. The parser deduplicates overlapping inputs. Omitting `--month` processes all transaction dates in the supplied files.

## Local-only workflow

Run the parser without `--interactive` to prepare a CSV or queue unresolved rows without connecting to Google Sheets. Run the reviewer separately, then rerun the parser with `--decisions` if you made any one-time decisions.

```sh
python3 src/prepare_budget_upload.py --discover discover-sample/*.csv --psecu psecu-sample/*.csv
python3 src/review_suggested_rules.py
python3 src/prepare_budget_upload.py --discover discover-sample/*.csv --psecu psecu-sample/*.csv \
  --decisions intermediate/upload_ready.review.decisions.csv
```

Omit `--decisions` if all rows are now covered by regex rules. The reviewer also has a practice mode, `python3 src/review_suggested_rules.py --examples`, that leaves your rules file alone.

Use the standalone uploader to check or upload to Google Sheets.

```sh
uv run src/upload_budget_to_sheets.py --dry-run
uv run src/upload_budget_to_sheets.py --confirm
```

## Rotate to a new year

Make a new copy of **Budgeting Template** in the configured Drive folder and give the service account Editor access to the copy. Set `BUDGET_SPREADSHEET_NAME` in `.env` to the new file's exact name, such as `2027 Budget`. If the folder changes, update `BUDGET_FOLDER_ID` too. Set the new year in the copy's `Monthly Rollup!A1` and run the uploader with `--dry-run` to verify the destination.

## Google Sheets template

The `Transactions` tab receives appended rows. The `Monthly Rollup` tab groups amounts by transaction date and final category. Its year is in `A1`. Enter planned amounts in **Budgeted**. **Actual** is calculated, with debits negative and credits positive.


## Private merchant lookup

Both import workflows prioritize a valid one-time decision, then a remembered merchant, then regex rules. Local CSV decisions are used when supplied via `--decisions` or resumed during interactive review. Regex coverage measures the original regex matches independently of merchant assignments.

The `r` action saves only a normalized merchant name and category after confirmation. Matching ignores case, repeated whitespace, common payment prefixes (SP, SQ *, PAYPAL *), trailing store numbers marked with # and trailing numbers of four or more digits separated by whitespace. The remaining name must match exactly. Review the preview carefully because different locations can share a name.

SQLite creates `~/.local/share/budget-handler/merchants.sqlite3` on first save with owner-only access. The application refuses to store the table inside this project. The database is separate from the ledger and never exported or uploaded by the application. The normal transaction output still includes the original description, category and evaluator. Keep local exports and any database backups private.

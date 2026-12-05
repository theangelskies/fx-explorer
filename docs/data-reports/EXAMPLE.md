> **This is an EXAMPLE, not a real report.** It was written by hand from the test scenarios
> (`evals/steward/`) to show the format. Real reports from `fx_explorer steward` are saved next to this
> file as `<YYYY-MM-DD>.md`, and these numbers are not from your database.

# Data report 2026-04-02

## Summary
Data is current to 2026-03-31 (2 days behind, normal). One failed import run was found and repaired. One
gap is a source holiday and one big move is real. One large re-import needs your decision.

## Actions taken
- `rerun_import` USD, GBP, JPY, 2026-03-30..2026-03-31: run 7, inserted 6 rows.

## Findings
| status | what | evidence |
|---|---|---|
| fixed | Import run 5 failed (2026-03-30..2026-03-31, HTTP 503) | `list_import_runs(status=failed)`; re-run inserted 6 rows; `find_gaps(USD)` now shows none |
| explained | 2026-03-18 missing for all currencies | `find_gaps(USD)`: scope all_currencies; `check_source`: missing_at_source |
| explained | JPY +6.00% on 2026-03-05 | `find_outliers(JPY)`; `check_source`: match (about 169.6 at the source too) |
| needs human | A failed run covered 2026-01-01..2026-02-27; nothing is stored before March | `list_import_runs`; `rerun_import` would be 58 days, so it became a pending action (NOT run) |

## Needs human
- Decide whether to re-import 2026-01-01..2026-02-27 for USD, GBP, JPY (58 days, over the 31-day limit).
  Run `python -m fx_explorer steward` from a terminal and answer `y`, or run the backfill yourself.

## Coverage
| quote | first date | last date | rows | days behind |
|---|---|---|---|---|
| USD | 2026-03-02 | 2026-03-31 | 21 | 2 |
| GBP | 2026-03-02 | 2026-03-31 | 21 | 2 |
| JPY | 2026-03-02 | 2026-03-31 | 21 | 2 |

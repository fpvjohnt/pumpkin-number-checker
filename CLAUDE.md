# Pumpkin Labs number checker

## Goal

Pumpkin Labs' first product validates dashboard and AI-generated metrics
against raw source data. AI is never the sole source of truth: a number a
dashboard or an LLM produces is a *claim*, and the product checks that claim
against the data before anyone trusts it.

Version 0.1 is a single command-line script that checks one metric at a time.

## Stack

- Python 3.12 (standard library + pandas; keep dependencies minimal)
- Google BigQuery via `google-cloud-bigquery` (Application Default Credentials)
- Later: Looker, so checked metrics can be compared with what Looker shows
- Tests: pytest, with BigQuery replaced by a fake client (no credentials needed)

Ask before adding any other framework or library.

## The rule: every metric is checked two ways

Each metric must be computed from source data by two independent methods, and
the checker flags the metric if the two methods disagree, even when the claimed
number matches one of them. In `check_metric.py`:

1. **Method 1** runs the metric's SQL against the raw BigQuery table and compares
   the result with the claimed value (MATCH / MISMATCH with difference and
   percent difference).
2. **Method 2** recomputes the same metric differently: either a second SQL
   query (for example `COUNT(*)` vs `COUNT(DISTINCT id)`) or pulling raw rows
   and aggregating them in pandas (for example a `SUM` done in Python).

A check with no second method prints `Cross-check: NONE` and should be treated
as incomplete. Never hard-code or "remember" a number as the truth; recompute it.

The same rule covers warnings: `scan_table.py` raises a warning only when a
real query against the source data shows the problem (the actual min/max, the
actual duplicate count, the actual null share). A column name alone is never
enough to warn; it only decides which rule to test.

## Layout

- `check_metric.py` - the checker and its single-metric CLI (everything in one file on purpose)
- `check_batch.py` - runs every check in a JSON config, prints a summary, exits non-zero on failure
- `scan_table.py` - profiles every column of a table and warns about silent-mistake risks
  (amount typed as time, duplicate ids, numbers stored as strings, high nulls); prints true
  SUMs two ways for amount columns
- `examples/austin_bikeshare.json` - batch config with two matching claims and one planted error;
  `examples/sql/` holds SQL referenced from it as `@sql/file.sql`
- `examples/demo.py` - two checks against `bigquery-public-data.austin_bikeshare.bikeshare_trips`:
  one claim that matches, one planted wrong number that gets caught
- `examples/dashboard_claims.json` - the "dashboard numbers" the demo validates
- `tests/` - offline tests with a fake BigQuery client (`test_check_metric.py`, `test_check_batch.py`,
  `test_scan_table.py`)
- `README.md` - setup, auth, how to run

## Conventions

- Keep the code simple and well commented; prefer plain functions and dataclasses.
- Pure logic (comparison, tolerance, pandas recompute) stays separate from
  BigQuery access so it can be tested without credentials.
- The BigQuery client is always injected (`client=...`) so tests can fake it.
- Exit codes: 0 pass, 1 mismatch or cross-check disagreement, 2 error.
- Queries bill to GCP project `pumpkin-labs-516794` (BigQuery sandbox, no billing account);
  auth is Application Default Credentials from `gcloud auth application-default login`.
- Config files are JSON (standard library). Ask before switching to YAML or adding PyYAML.
- Tests must run offline: `pytest` from the project root.
- Do not commit credentials or service-account keys.

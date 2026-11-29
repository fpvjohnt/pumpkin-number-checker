# Pumpkin Labs number checker (v0.1)

Checks a number that a dashboard or an AI produced against the raw source data
in BigQuery. The claim is compared with the metric computed from the raw table,
and the metric is recomputed a second, independent way so a wrong definition or
a data problem gets flagged too. AI is never the sole source of truth.

**Demo video (40 s):** [watch the checker catch a wrong dashboard number](https://github.com/fpvjohnt/pumpkin-number-checker/releases/download/v0.1/pumpkin-labs-demo.mp4)
(attached to [release v0.1](https://github.com/fpvjohnt/pumpkin-number-checker/releases/tag/v0.1)).

## Setup

Requires Python 3.10 or newer.

```powershell
cd D:\Pumpkin
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Dependencies: `google-cloud-bigquery`, `pandas`, `pytest`.

## Auth

The script uses Google Application Default Credentials. Pick one:

1. **Your own Google account** (easiest for development). Install the
   [gcloud CLI](https://cloud.google.com/sdk/docs/install), then:

   ```powershell
   gcloud auth application-default login
   gcloud config set project YOUR_PROJECT_ID
   ```

2. **A service account key.** Create a key in the Google Cloud console, give
   the account the *BigQuery Job User* role on your project, and point the
   environment at the file:

   ```powershell
   $env:GOOGLE_APPLICATION_CREDENTIALS = "C:\path\to\key.json"
   ```

Public datasets are free to read, but queries are billed to a project you own,
so you need a Google Cloud project with BigQuery enabled. Pass it with
`--project YOUR_PROJECT_ID` or set `$env:GOOGLE_CLOUD_PROJECT`. The demo
queries scan a few megabytes, well inside the free monthly tier.

## Run a check

Every check takes a metric name, the SQL that computes it from a raw table, the
number the dashboard or AI claimed, and an optional tolerance. Add one second
method so the metric is checked two ways.

**Method 2a: a second SQL query.** Example: count rows two ways.

```powershell
python check_metric.py --metric total_trips `
  --sql 'SELECT COUNT(*) FROM `bigquery-public-data.austin_bikeshare.bikeshare_trips`' `
  --cross-check-sql 'SELECT COUNT(DISTINCT trip_id) FROM `bigquery-public-data.austin_bikeshare.bikeshare_trips`' `
  --claimed 1500000
```

**Method 2b: pull rows and aggregate in pandas.** Example: a SUM done in SQL
and again in Python.

```powershell
python check_metric.py --metric total_minutes_2017 `
  --sql 'SELECT SUM(duration_minutes) FROM `bigquery-public-data.austin_bikeshare.bikeshare_trips` WHERE EXTRACT(YEAR FROM start_time) = 2017' `
  --rows-sql 'SELECT duration_minutes FROM `bigquery-public-data.austin_bikeshare.bikeshare_trips` WHERE EXTRACT(YEAR FROM start_time) = 2017' `
  --agg sum --column duration_minutes `
  --claimed 7000000 --tolerance 0.5%
```

Notes:

- In PowerShell, wrap SQL in **single quotes** so BigQuery's backticks are not
  treated as escape characters.
- Any SQL argument can be `@path\to\query.sql` to read the SQL from a file.
- `--tolerance` is an absolute amount (`5`) or a percent of the claim (`0.5%`).
  The default is 0, meaning an exact match.
- `--agg` is one of `sum`, `count`, `count_distinct`, `mean`, `min`, `max`.
  `count` counts rows; the others use `--column` (default: first column).

### Output

```
Metric:       total_trips_2017
Result:       MISMATCH
  actual:     187,868
  claimed:    300,000
  difference: -112,132
  % diff:     -37.3773%
Cross-check:  AGREES (alternative SQL)
  method 1:   187,868
  method 2:   187,868
```

(Real output from the demo's planted example, run 2026-11-27.) Exit codes: `0` the claim matches and the
two methods agree, `1` mismatch or the two methods disagree, `2` a usage or
query error.

## Run many checks from a config

`check_batch.py` runs every check listed in a JSON file, prints each report and
a summary table, and exits non-zero if any metric mismatched or its two methods
disagreed. This is the day-to-day way to use the checker: keep one config per
dashboard, with the dashboard's numbers as the `claimed` values.

```powershell
python check_batch.py examples\austin_bikeshare.json
python check_batch.py examples\austin_bikeshare.json --summary-only
```

Config shape:

```json
{
  "project": "my-gcp-project",
  "defaults": { "tolerance": "0" },
  "checks": [
    {
      "metric": "total_trips_2017",
      "sql": "@sql/total_trips_2017.sql",
      "claimed": 187868,
      "cross_check_sql": "SELECT COUNT(DISTINCT trip_id) FROM ..."
    },
    {
      "metric": "total_minutes_2017",
      "sql": "SELECT SUM(duration_minutes) FROM ...",
      "claimed": 7000000,
      "tolerance": "0.5%",
      "rows_sql": "SELECT duration_minutes FROM ...",
      "agg": "sum",
      "column": "duration_minutes"
    }
  ]
}
```

Each check takes the same fields as the CLI flags. `@file.sql` paths are
relative to the config file. `defaults` are applied to every check that does
not set the key itself. A query that fails is reported as ERROR and the other
checks still run. Exit codes: `0` all passed, `1` any failed, `2` config error
or any query error.

Summary output looks like:

```
METRIC                     RESULT    ACTUAL   CLAIMED  DIFF      CROSS-CHECK
active_months_2017         MATCH     12       12       0         agrees
total_trips_2017           MISMATCH  187,868  300,000  -112,132  agrees
total_trips_2017_verified  MATCH     187,868  187,868  0         agrees

3 checks: 2 passed, 1 failed, 0 errors
```

## Scan a table for silent mistakes

`scan_table.py` looks at a table before anyone builds a dashboard on it. It
profiles every column with a real query (rows, nulls, distinct values, min,
max) and warns about the columns that are easy to get wrong:

| Warning | What the data showed | Why it matters |
|---|---|---|
| `amount_as_time` | A numeric column named like an amount or duration has values outside 0 to 59 | A BI tool that auto-types it as a time part turns SUM into a count of distinct values |
| `duplicate_ids` | An id-like column repeats values | COUNT(*) and COUNT(DISTINCT id) disagree; totals may double count |
| `numeric_as_string` | Every value in a STRING column is a number | It will not SUM or AVG, and sorts alphabetically |
| `high_nulls` | More than 20% of values are NULL | Averages describe only the rows with a value |

For each amount column it also prints the true SUM computed two ways (SQL and
pandas), so you can hold it up against the dashboard.

```powershell
python scan_table.py bigquery-public-data.austin_bikeshare.bikeshare_trips `
  --where 'EXTRACT(YEAR FROM start_time) = 2017' --project YOUR_PROJECT_ID
```

On the 2017 bikeshare trips it flags `duration_minutes` as an amount (values
2 to 5,274) and prints its true total, 6,053,804. That is the column Looker
Studio auto-typed as a time part and showed as 889. Use `--row-limit` to skip
the pandas pull on very large tables. Exit codes: `0` no warnings, `1`
warnings, `2` error.

## Demo

Runs two checks against the public table
`bigquery-public-data.austin_bikeshare.bikeshare_trips`, restricted to 2017 so
the numbers stay stable as the table grows:

- `active_months_2017`: the dashboard claims 12 months with trips. Expected MATCH.
- `total_trips_2017`: the dashboard claims a planted round number. Expected MISMATCH.

```powershell
python examples\demo.py --project YOUR_PROJECT_ID
```

The claims live in `examples\dashboard_claims.json`; edit them to try your own
numbers. The demo exits `0` only when the matching example matches and the
planted error is caught.

## Tests

The tests replace BigQuery with a fake client, so they need no credentials and
no network:

```powershell
pytest
```

## How it works

`check_metric.py` holds the checker; `check_batch.py` loops over it and
`scan_table.py` reuses its query helpers:

- `run_scalar_query` runs SQL that must return one value.
- `run_rows_query` and `recompute_in_pandas` pull raw rows and aggregate them in Python.
- `compare` produces the MATCH / MISMATCH verdict with difference and percent difference.
- `check_metric` runs method 1, then method 2, and returns a `CheckResult`.
- `main` is the command line.

The BigQuery client is always passed in, which is what lets the tests fake it.

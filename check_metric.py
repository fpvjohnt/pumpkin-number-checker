"""
check_metric.py - Pumpkin Labs number checker, version 0.1

Validates a single dashboard or AI-generated metric against the raw source
data in BigQuery. The AI (or the dashboard) is never the source of truth; the
number it produced is only a *claim*, and this script checks that claim two
ways against the raw table:

  Method 1  Run the metric SQL you provide and compare the result with the
            claimed number (MATCH / MISMATCH, with difference and % difference).

  Method 2  Recompute the same metric a *different* way and flag it if the two
            methods disagree. Two flavours are supported:
              a) a second SQL query (e.g. COUNT(*) vs COUNT(DISTINCT id)), or
              b) pull raw rows and aggregate them in pandas (e.g. SUM in Python).

Usage (PowerShell; single quotes keep BigQuery's backticks literal):

  python check_metric.py --metric total_trips `
      --sql 'SELECT COUNT(*) FROM `bigquery-public-data.austin_bikeshare.bikeshare_trips`' `
      --claimed 1500000 --tolerance 0 `
      --cross-check-sql 'SELECT COUNT(DISTINCT trip_id) FROM `bigquery-public-data.austin_bikeshare.bikeshare_trips`'

Any SQL argument may be written as @path/to/file.sql to read it from a file.

Exit codes: 0 = MATCH and cross-check agrees, 1 = MISMATCH or cross-check
disagreement, 2 = usage or query error.
"""

from __future__ import annotations

import argparse
import math
import sys
from dataclasses import dataclass
from typing import Optional

import pandas as pd

# Aggregations method 2b can run in pandas over the pulled rows.
PANDAS_AGGREGATIONS = ("sum", "count", "count_distinct", "mean", "min", "max")

# Two recomputations of the same metric are treated as agreeing when they are
# within this relative tolerance. Integer counts will match exactly; SUMs of
# floats may differ in the last bits between BigQuery and pandas.
CROSS_CHECK_REL_TOL = 1e-9


# --------------------------------------------------------------------------- #
# Result types
# --------------------------------------------------------------------------- #
@dataclass
class Comparison:
    """Method 1: the actual value from source data versus the claimed value."""

    actual: float
    claimed: float
    tolerance: float  # absolute tolerance that was applied
    difference: float  # actual - claimed
    pct_difference: Optional[float]  # difference as % of claimed; None if claimed == 0
    matches: bool


@dataclass
class CrossCheck:
    """Method 2: the metric recomputed a second, independent way."""

    description: str
    method_one: float  # value from the primary SQL
    method_two: float  # value from the alternative computation
    agrees: bool


@dataclass
class CheckResult:
    """Everything the checker learned about one metric."""

    metric: str
    comparison: Comparison
    cross_check: Optional[CrossCheck]  # None when no second method was supplied

    @property
    def passed(self) -> bool:
        """True only when the claim matches AND the two methods agree."""
        cross_ok = self.cross_check is None or self.cross_check.agrees
        return self.comparison.matches and cross_ok


# --------------------------------------------------------------------------- #
# BigQuery access
# --------------------------------------------------------------------------- #
def make_client(project: Optional[str] = None):
    """Create a BigQuery client using Application Default Credentials.

    Imported lazily so that `import check_metric` (and the tests, which inject a
    fake client) never needs network access or credentials.
    """
    from google.cloud import bigquery

    return bigquery.Client(project=project)


def run_scalar_query(client, sql: str) -> float:
    """Run SQL that must return exactly one row with one column; return it as float."""
    rows = list(client.query(sql).result())
    if len(rows) != 1:
        raise ValueError(f"expected exactly 1 row, got {len(rows)} for SQL:\n{sql}")
    row = rows[0]
    if len(row) != 1:
        raise ValueError(f"expected exactly 1 column, got {len(row)} for SQL:\n{sql}")
    value = row[0]
    if value is None:
        raise ValueError(f"query returned NULL for SQL:\n{sql}")
    return float(value)


def run_rows_query(client, sql: str) -> pd.DataFrame:
    """Run SQL and return all rows as a pandas DataFrame.

    Rows are converted by hand (not `to_dataframe()`) so no extra BigQuery
    extras such as db-dtypes are required.
    """
    rows = client.query(sql).result()
    return pd.DataFrame([dict(row.items()) for row in rows])


def recompute_in_pandas(df: pd.DataFrame, agg: str, column: Optional[str] = None) -> float:
    """Aggregate pulled rows in pandas, independently of BigQuery's aggregation.

    `count` counts rows (like COUNT(*)); the other aggregations work on one
    column, which defaults to the first column of the result.
    """
    if agg not in PANDAS_AGGREGATIONS:
        raise ValueError(f"unknown aggregation {agg!r}; choose one of {PANDAS_AGGREGATIONS}")

    if agg == "count":
        return float(len(df))

    if df.empty:
        # No rows: a sum is 0 and there are 0 distinct values, but mean/min/max
        # are undefined, so refuse rather than invent a number.
        if agg in ("sum", "count_distinct"):
            return 0.0
        raise ValueError(f"cannot compute {agg} over zero rows")

    if column is None:
        column = df.columns[0]
    series = df[column]

    if agg == "sum":
        return float(series.sum())
    if agg == "count_distinct":
        return float(series.nunique())
    if agg == "mean":
        return float(series.mean())
    if agg == "min":
        return float(series.min())
    return float(series.max())  # agg == "max"


# --------------------------------------------------------------------------- #
# Comparison logic (pure functions, easy to test)
# --------------------------------------------------------------------------- #
def compare(actual: float, claimed: float, tolerance: float = 0.0) -> Comparison:
    """Compare the actual value with the claim, allowing an absolute tolerance."""
    if tolerance < 0:
        raise ValueError("tolerance must be >= 0")
    difference = actual - claimed
    pct_difference = (difference / claimed * 100.0) if claimed != 0 else None
    return Comparison(
        actual=actual,
        claimed=claimed,
        tolerance=tolerance,
        difference=difference,
        pct_difference=pct_difference,
        matches=abs(difference) <= tolerance,
    )


def parse_tolerance(text: str, claimed: float) -> float:
    """Turn a CLI tolerance such as '5', '0.5' or '2%' into an absolute number."""
    text = text.strip()
    if text.endswith("%"):
        pct = float(text[:-1])
        if pct < 0:
            raise ValueError("tolerance must be >= 0")
        return abs(claimed) * pct / 100.0
    value = float(text)
    if value < 0:
        raise ValueError("tolerance must be >= 0")
    return value


def values_agree(a: float, b: float) -> bool:
    """Do two recomputations of the same metric agree (up to float noise)?"""
    return math.isclose(a, b, rel_tol=CROSS_CHECK_REL_TOL, abs_tol=CROSS_CHECK_REL_TOL)


# --------------------------------------------------------------------------- #
# The check itself
# --------------------------------------------------------------------------- #
def check_metric(
    metric: str,
    sql: str,
    claimed: float,
    tolerance: float = 0.0,
    *,
    client,
    cross_check_sql: Optional[str] = None,
    rows_sql: Optional[str] = None,
    agg: Optional[str] = None,
    column: Optional[str] = None,
) -> CheckResult:
    """Check one metric two ways against source data.

    Exactly one of `cross_check_sql` (method 2a) or `rows_sql` + `agg`
    (method 2b) should be given. If neither is, only method 1 runs and the
    result carries no cross-check; callers should treat that as incomplete.
    """
    if cross_check_sql and rows_sql:
        raise ValueError("give either cross_check_sql or rows_sql, not both")
    if rows_sql and not agg:
        raise ValueError("rows_sql needs an aggregation (agg=...)")

    # Method 1: the metric as defined, straight from the raw table.
    actual = run_scalar_query(client, sql)
    comparison = compare(actual, claimed, tolerance)

    # Method 2: the same metric, computed differently.
    cross_check = None
    if cross_check_sql:
        other = run_scalar_query(client, cross_check_sql)
        cross_check = CrossCheck(
            description="alternative SQL",
            method_one=actual,
            method_two=other,
            agrees=values_agree(actual, other),
        )
    elif rows_sql:
        frame = run_rows_query(client, rows_sql)
        other = recompute_in_pandas(frame, agg, column)
        cross_check = CrossCheck(
            description=f"pandas {agg} over {len(frame)} pulled rows",
            method_one=actual,
            method_two=other,
            agrees=values_agree(actual, other),
        )

    return CheckResult(metric=metric, comparison=comparison, cross_check=cross_check)


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def _fmt(value: float) -> str:
    """Format numbers without a trailing .0 for integers."""
    if float(value).is_integer():
        return f"{int(value):,}"
    return f"{value:,.4f}"


def format_report(result: CheckResult) -> str:
    """Render a CheckResult as the text the CLI prints."""
    c = result.comparison
    lines = [
        f"Metric:       {result.metric}",
        f"Result:       {'MATCH' if c.matches else 'MISMATCH'}",
        f"  actual:     {_fmt(c.actual)}",
        f"  claimed:    {_fmt(c.claimed)}",
        f"  difference: {_fmt(c.difference)}",
    ]
    if c.pct_difference is None:
        lines.append("  % diff:     n/a (claimed value is 0)")
    else:
        lines.append(f"  % diff:     {c.pct_difference:+.4f}%")
    if c.tolerance:
        lines.append(f"  tolerance:  {_fmt(c.tolerance)}")

    x = result.cross_check
    if x is None:
        lines.append("Cross-check:  NONE (metric was only checked one way)")
    else:
        status = "AGREES" if x.agrees else "DISAGREES"
        lines.append(f"Cross-check:  {status} ({x.description})")
        lines.append(f"  method 1:   {_fmt(x.method_one)}")
        lines.append(f"  method 2:   {_fmt(x.method_two)}")
        if not x.agrees:
            lines.append(f"  gap:        {_fmt(x.method_two - x.method_one)}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def load_sql(arg: Optional[str]) -> Optional[str]:
    """Return the SQL text; an argument of the form @file.sql is read from disk."""
    if arg is None:
        return None
    if arg.startswith("@"):
        with open(arg[1:], encoding="utf-8") as handle:
            return handle.read()
    return arg


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check a claimed metric against raw BigQuery data, two ways.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--metric", required=True, help="name of the metric being checked")
    parser.add_argument("--sql", required=True, help="SQL returning one value, or @file.sql")
    parser.add_argument("--claimed", required=True, type=float, help="number the dashboard/AI claimed")
    parser.add_argument(
        "--tolerance",
        default="0",
        help="allowed absolute difference (e.g. 5) or percent (e.g. 1%%); default 0",
    )
    group = parser.add_argument_group("second check method (use one)")
    group.add_argument("--cross-check-sql", help="alternative SQL returning one value, or @file.sql")
    group.add_argument("--rows-sql", help="SQL returning raw rows to aggregate in pandas, or @file.sql")
    group.add_argument("--agg", choices=PANDAS_AGGREGATIONS, help="pandas aggregation for --rows-sql")
    group.add_argument("--column", help="column to aggregate (default: first column)")
    parser.add_argument("--project", help="GCP project to bill queries to (default: ADC project)")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cross_check_sql and args.rows_sql:
        parser.error("use either --cross-check-sql or --rows-sql, not both")
    if args.rows_sql and not args.agg:
        parser.error("--rows-sql requires --agg")

    try:
        tolerance = parse_tolerance(args.tolerance, args.claimed)
        client = make_client(args.project)
        result = check_metric(
            metric=args.metric,
            sql=load_sql(args.sql),
            claimed=args.claimed,
            tolerance=tolerance,
            client=client,
            cross_check_sql=load_sql(args.cross_check_sql),
            rows_sql=load_sql(args.rows_sql),
            agg=args.agg,
            column=args.column,
        )
    except Exception as exc:  # noqa: BLE001 - report any failure plainly and exit 2
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(format_report(result))
    return 0 if result.passed else 1


if __name__ == "__main__":
    sys.exit(main())

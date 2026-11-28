"""
scan_table.py - find "silent mistakes" waiting to happen in a BigQuery table.

The checker caught a real one: a BI tool treated duration_minutes as a time of
day and showed 889 instead of about six million. Nothing looked broken. This
script looks at a table BEFORE anyone builds a dashboard on it and warns about
columns that are easy to get wrong. Every warning is backed by a real query
against the source data; nothing is inferred from names alone.

For each column it runs one profiling query (row count, nulls, distinct count,
min, max) and then checks:

  amount_as_time      numeric column whose name says "amount/duration" but whose
                      values fall outside 0..59, so it must not be typed as a
                      time or date part
  duplicate_ids       id-like column with duplicate values, so COUNT(*) and
                      COUNT(DISTINCT id) disagree and totals may double count
  numeric_as_string   STRING column where every non-null value is a number
  high_nulls          more than 20% of values are NULL, which skews averages

For each amount column it also computes the true SUM two ways (SQL SUM, and
pandas over the pulled rows) so the number can be compared with a dashboard.

Usage:

  python scan_table.py bigquery-public-data.austin_bikeshare.bikeshare_trips
  python scan_table.py bigquery-public-data.austin_bikeshare.bikeshare_trips `
      --where "EXTRACT(YEAR FROM start_time) = 2017" --row-limit 500000

Exit codes: 0 no warnings, 1 warnings found, 2 error.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from typing import Optional

import check_metric

# Column names containing any of these words are treated as amounts/durations.
AMOUNT_WORDS = ("minute", "second", "duration", "amount", "total", "qty", "quantity", "count")

# BigQuery type names that hold numbers (both API spellings).
NUMERIC_TYPES = {"INTEGER", "INT64", "FLOAT", "FLOAT64", "NUMERIC", "BIGNUMERIC"}

# Types we cannot profile with MIN/MAX/COUNT DISTINCT in plain SQL.
SKIP_TYPES = {"RECORD", "STRUCT", "ARRAY", "GEOGRAPHY", "JSON"}

# A time-of-day part (hour, minute, second) never leaves this range.
TIME_OF_DAY_MIN, TIME_OF_DAY_MAX = 0, 59

# Above this share of NULLs a column's averages are not trustworthy.
NULL_SHARE_LIMIT = 0.20

# Pandas cross-check pulls at most this many rows unless --row-limit says otherwise.
DEFAULT_ROW_LIMIT = 1_000_000


# --------------------------------------------------------------------------- #
# Result types
# --------------------------------------------------------------------------- #
@dataclass
class ColumnProfile:
    """What one profiling query told us about one column."""

    name: str
    type: str
    row_count: int
    null_count: int
    distinct_count: int
    min_value: object
    max_value: object
    numeric_like_count: Optional[int] = None  # STRING columns only

    @property
    def non_null_count(self) -> int:
        return self.row_count - self.null_count

    @property
    def null_share(self) -> float:
        return self.null_count / self.row_count if self.row_count else 0.0

    @property
    def is_numeric(self) -> bool:
        return self.type.upper() in NUMERIC_TYPES

    @property
    def is_amount(self) -> bool:
        """Numeric and named like an amount or duration."""
        lowered = self.name.lower()
        return self.is_numeric and any(word in lowered for word in AMOUNT_WORDS)

    @property
    def is_id_like(self) -> bool:
        lowered = self.name.lower()
        return lowered == "id" or lowered.endswith("_id") or lowered.endswith("id")


@dataclass
class Warning:
    """One risk, in plain English, with the evidence and a fix."""

    kind: str
    column: str
    message: str
    fix: str


@dataclass
class SumCheck:
    """SUM of an amount column computed two ways."""

    column: str
    sql_sum: float
    pandas_sum: Optional[float]  # None when the pandas pull was skipped
    rows_pulled: int
    skipped_reason: Optional[str] = None

    @property
    def agrees(self) -> Optional[bool]:
        if self.pandas_sum is None:
            return None
        return check_metric.values_agree(self.sql_sum, self.pandas_sum)


@dataclass
class ScanResult:
    table: str
    where: Optional[str]
    profiles: list[ColumnProfile] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # columns we could not profile
    warnings: list[Warning] = field(default_factory=list)
    sums: list[SumCheck] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# SQL builders (pure functions, so tests can build the same strings)
# --------------------------------------------------------------------------- #
def _where_clause(where: Optional[str]) -> str:
    return f" WHERE {where}" if where else ""


def profile_sql(table: str, column: str, col_type: str, where: Optional[str] = None) -> str:
    """One query that profiles one column. Returns a single row."""
    col = f"`{column}`"
    upper = col_type.upper()
    if upper in NUMERIC_TYPES or upper in {"STRING", "DATE", "DATETIME", "TIMESTAMP", "TIME"}:
        min_expr, max_expr = f"MIN({col})", f"MAX({col})"
    else:
        # BOOLEAN, BYTES and friends: min/max are not meaningful, keep the query simple.
        min_expr, max_expr = "NULL", "NULL"
    numeric_like = (
        f"COUNTIF(SAFE_CAST({col} AS FLOAT64) IS NOT NULL) AS numeric_like_count"
        if upper == "STRING"
        else "NULL AS numeric_like_count"
    )
    return (
        "SELECT COUNT(*) AS row_count, "
        f"COUNTIF({col} IS NULL) AS null_count, "
        f"COUNT(DISTINCT {col}) AS distinct_count, "
        f"{min_expr} AS min_value, {max_expr} AS max_value, "
        f"{numeric_like} "
        f"FROM `{table}`{_where_clause(where)}"
    )


def sum_sql(table: str, column: str, where: Optional[str] = None) -> str:
    return f"SELECT SUM(`{column}`) FROM `{table}`{_where_clause(where)}"


def rows_sql(table: str, column: str, where: Optional[str] = None) -> str:
    return f"SELECT `{column}` FROM `{table}`{_where_clause(where)}"


# --------------------------------------------------------------------------- #
# Profiling
# --------------------------------------------------------------------------- #
def get_columns(client, table: str) -> list[tuple[str, str, str]]:
    """Return (name, type, mode) for every column in the table."""
    schema = client.get_table(table).schema
    return [(f.name, f.field_type, f.mode) for f in schema]


def profile_column(client, table: str, name: str, col_type: str, where: Optional[str]) -> ColumnProfile:
    frame = check_metric.run_rows_query(client, profile_sql(table, name, col_type, where))
    if len(frame) != 1:
        raise ValueError(f"profile query for {name} returned {len(frame)} rows")
    row = frame.iloc[0]
    numeric_like = row["numeric_like_count"]
    return ColumnProfile(
        name=name,
        type=col_type,
        row_count=int(row["row_count"]),
        null_count=int(row["null_count"]),
        distinct_count=int(row["distinct_count"]),
        min_value=row["min_value"],
        max_value=row["max_value"],
        numeric_like_count=None if numeric_like is None or numeric_like != numeric_like else int(numeric_like),
    )


# --------------------------------------------------------------------------- #
# Warning rules (pure functions over a profile)
# --------------------------------------------------------------------------- #
def check_amount_as_time(p: ColumnProfile) -> Optional[Warning]:
    if not p.is_amount or p.non_null_count == 0:
        return None
    lo, hi = float(p.min_value), float(p.max_value)
    if TIME_OF_DAY_MIN <= lo and hi <= TIME_OF_DAY_MAX:
        return None  # could genuinely be a time part; nothing to say
    return Warning(
        kind="amount_as_time",
        column=p.name,
        message=(
            f"{p.name} is an amount, not a time of day: values run from "
            f"{check_metric._fmt(lo)} to {check_metric._fmt(hi)}, outside 0-59. "
            "If a BI tool auto-types it as a date/time part, SUM and AVG silently "
            "turn into a count of distinct values."
        ),
        fix="Set the field type to Number in the dashboard's data source, then re-check the total.",
    )


def check_duplicate_ids(p: ColumnProfile) -> Optional[Warning]:
    if not p.is_id_like or p.non_null_count == 0:
        return None
    duplicates = p.non_null_count - p.distinct_count
    if duplicates <= 0:
        return None
    return Warning(
        kind="duplicate_ids",
        column=p.name,
        message=(
            f"{p.name} has {check_metric._fmt(duplicates)} duplicate values "
            f"({check_metric._fmt(p.distinct_count)} distinct in "
            f"{check_metric._fmt(p.non_null_count)} rows), so COUNT(*) and "
            f"COUNT(DISTINCT {p.name}) disagree. Expected if it points at another table "
            "(a bike, a station); a problem if it is meant to be this table's unique key."
        ),
        fix=f"If {p.name} should be unique, de-duplicate before summing; otherwise count it with COUNT(DISTINCT {p.name}).",
    )


def check_numeric_as_string(p: ColumnProfile) -> Optional[Warning]:
    if p.type.upper() != "STRING" or p.numeric_like_count is None or p.non_null_count == 0:
        return None
    if p.numeric_like_count != p.non_null_count:
        return None
    note = (
        "That is fine for an identifier, but it will not SUM or AVG."
        if p.is_id_like
        else "SUM and AVG will not work on it, and sorting is alphabetical (10 before 9)."
    )
    return Warning(
        kind="numeric_as_string",
        column=p.name,
        message=f"{p.name} is stored as STRING but every non-null value is numeric. {note}",
        fix=f"If it is a measure, CAST({p.name} AS FLOAT64) or fix the type upstream; if it is an id, leave it as text.",
    )


def check_high_nulls(p: ColumnProfile) -> Optional[Warning]:
    if p.row_count == 0 or p.null_share <= NULL_SHARE_LIMIT:
        return None
    return Warning(
        kind="high_nulls",
        column=p.name,
        message=(
            f"{p.name} is {p.null_share:.0%} NULL ({check_metric._fmt(p.null_count)} of "
            f"{check_metric._fmt(p.row_count)} rows). Averages ignore NULLs, so AVG "
            "describes only the rows that have a value."
        ),
        fix="Report the null share next to any average, or COALESCE to 0 only if 0 is the true meaning.",
    )


RULES = (check_amount_as_time, check_duplicate_ids, check_numeric_as_string, check_high_nulls)


def warnings_for(profile: ColumnProfile) -> list[Warning]:
    return [w for rule in RULES if (w := rule(profile)) is not None]


# --------------------------------------------------------------------------- #
# Sum two ways
# --------------------------------------------------------------------------- #
def sum_two_ways(client, table: str, p: ColumnProfile, where: Optional[str], row_limit: int) -> SumCheck:
    sql_total = check_metric.run_scalar_query(client, sum_sql(table, p.name, where))
    if p.row_count > row_limit:
        return SumCheck(
            column=p.name,
            sql_sum=sql_total,
            pandas_sum=None,
            rows_pulled=0,
            skipped_reason=f"{check_metric._fmt(p.row_count)} rows exceeds --row-limit {check_metric._fmt(row_limit)}",
        )
    frame = check_metric.run_rows_query(client, rows_sql(table, p.name, where))
    pandas_total = check_metric.recompute_in_pandas(frame, "sum", p.name)
    return SumCheck(column=p.name, sql_sum=sql_total, pandas_sum=pandas_total, rows_pulled=len(frame))


# --------------------------------------------------------------------------- #
# The scan
# --------------------------------------------------------------------------- #
def scan_table(client, table: str, where: Optional[str] = None, row_limit: int = DEFAULT_ROW_LIMIT) -> ScanResult:
    result = ScanResult(table=table, where=where)
    for name, col_type, mode in get_columns(client, table):
        if col_type.upper() in SKIP_TYPES or mode == "REPEATED":
            result.skipped.append(f"{name} ({col_type}{', repeated' if mode == 'REPEATED' else ''})")
            continue
        profile = profile_column(client, table, name, col_type, where)
        result.profiles.append(profile)
        result.warnings.extend(warnings_for(profile))
        if profile.is_amount and profile.non_null_count > 0:
            result.sums.append(sum_two_ways(client, table, profile, where, row_limit))
    return result


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def _short(value: object) -> str:
    if value is None or value != value:  # None or NaN
        return "-"
    if isinstance(value, (int, float)):
        return check_metric._fmt(value)
    text = str(value)
    return text if len(text) <= 19 else text[:16] + "..."


def format_report(result: ScanResult) -> str:
    lines = [f"Table:  {result.table}"]
    if result.where:
        lines.append(f"Filter: {result.where}")
    lines.append("")

    # Column profiles
    rows = [("COLUMN", "TYPE", "ROWS", "NULLS", "DISTINCT", "MIN", "MAX")]
    for p in result.profiles:
        rows.append(
            (
                p.name,
                p.type,
                check_metric._fmt(p.row_count),
                check_metric._fmt(p.null_count),
                check_metric._fmt(p.distinct_count),
                _short(p.min_value),
                _short(p.max_value),
            )
        )
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines += ["  ".join(c.ljust(widths[i]) for i, c in enumerate(r)).rstrip() for r in rows]
    if result.skipped:
        lines.append(f"Not profiled: {', '.join(result.skipped)}")
    lines.append("")

    # Sums two ways
    if result.sums:
        lines.append("True totals (amount columns, computed two ways):")
        for s in result.sums:
            if s.pandas_sum is None:
                lines.append(
                    f"  {s.column}: SQL SUM = {check_metric._fmt(s.sql_sum)}; "
                    f"pandas check skipped ({s.skipped_reason})"
                )
            else:
                verdict = "agree" if s.agrees else "DISAGREE"
                lines.append(
                    f"  {s.column}: SQL SUM = {check_metric._fmt(s.sql_sum)}; "
                    f"pandas sum over {check_metric._fmt(s.rows_pulled)} rows = "
                    f"{check_metric._fmt(s.pandas_sum)} -> {verdict}"
                )
        lines.append("")

    # Warnings
    if result.warnings:
        lines.append("Warnings:")
        for w in result.warnings:
            lines.append(f"  [{w.kind}] {w.message}")
            lines.append(f"      fix: {w.fix}")
        lines.append("")

    # Scorecard
    lines.append(f"Scorecard: {len(result.profiles)} columns scanned, {len(result.warnings)} warnings")
    for w in result.warnings:
        lines.append(f"  {w.kind:<18} {w.column}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Profile a BigQuery table and warn about columns that cause silent dashboard mistakes.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("table", help="project.dataset.table")
    parser.add_argument("--where", help="SQL filter applied to every query, e.g. \"EXTRACT(YEAR FROM start_time) = 2017\"")
    parser.add_argument(
        "--row-limit",
        type=int,
        default=DEFAULT_ROW_LIMIT,
        help=f"skip the pandas sum check when the table has more rows than this (default {DEFAULT_ROW_LIMIT:,})",
    )
    parser.add_argument("--project", help="GCP project to bill queries to (default: ADC project)")
    args = parser.parse_args(argv)

    try:
        client = check_metric.make_client(args.project)
        result = scan_table(client, args.table, args.where, args.row_limit)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    print(format_report(result))
    return 1 if result.warnings else 0


if __name__ == "__main__":
    sys.exit(main())

"""
check_batch.py - run many metric checks from one JSON config.

Each entry in the config is one call to check_metric.check_metric(); the
runner prints every report, then a summary table, and exits non-zero if any
metric mismatched or its two methods disagreed.

Config format (see examples/austin_bikeshare.json):

  {
    "project": "my-gcp-project",          # optional; --project overrides
    "defaults": {"tolerance": "0"},       # optional; applied to every check
    "checks": [
      {
        "metric": "total_trips_2017",
        "sql": "SELECT COUNT(*) FROM ...",          # or "@path/to/file.sql"
        "claimed": 300000,
        "tolerance": "0.5%",                        # optional, absolute or percent
        "cross_check_sql": "SELECT COUNT(DISTINCT trip_id) FROM ..."
      },
      {
        "metric": "total_minutes_2017",
        "sql": "SELECT SUM(duration_minutes) FROM ...",
        "claimed": 7000000,
        "rows_sql": "SELECT duration_minutes FROM ...",
        "agg": "sum",
        "column": "duration_minutes"                # optional
      }
    ]
  }

Usage:

  python check_batch.py examples/austin_bikeshare.json
  python check_batch.py examples/austin_bikeshare.json --project my-gcp-project

Exit codes: 0 all checks passed, 1 at least one failed, 2 config or query error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from typing import Optional

import check_metric

REQUIRED_KEYS = ("metric", "sql", "claimed")
KNOWN_KEYS = REQUIRED_KEYS + ("tolerance", "cross_check_sql", "rows_sql", "agg", "column")


@dataclass
class BatchItem:
    """One check that failed before it could run, or its finished result."""

    metric: str
    result: Optional[check_metric.CheckResult] = None
    error: Optional[str] = None

    @property
    def passed(self) -> bool:
        return self.result is not None and self.result.passed


# --------------------------------------------------------------------------- #
# Config loading
# --------------------------------------------------------------------------- #
def load_config(path: str) -> dict:
    """Read and validate the JSON config; raise ValueError with a clear message."""
    with open(path, encoding="utf-8") as handle:
        config = json.load(handle)

    checks = config.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ValueError("config needs a non-empty 'checks' list")

    defaults = config.get("defaults", {})
    seen = set()
    for i, spec in enumerate(checks):
        label = spec.get("metric", f"checks[{i}]")
        for key in REQUIRED_KEYS:
            if key not in spec:
                raise ValueError(f"{label}: missing required key '{key}'")
        unknown = set(spec) - set(KNOWN_KEYS)
        if unknown:
            raise ValueError(f"{label}: unknown keys {sorted(unknown)}")
        if spec["metric"] in seen:
            raise ValueError(f"duplicate metric name '{spec['metric']}'")
        seen.add(spec["metric"])
        if "cross_check_sql" in spec and "rows_sql" in spec:
            raise ValueError(f"{label}: use either cross_check_sql or rows_sql, not both")
        if "rows_sql" in spec and "agg" not in spec:
            raise ValueError(f"{label}: rows_sql needs an agg")
        # Fill in defaults (currently only tolerance is meaningful).
        for key, value in defaults.items():
            spec.setdefault(key, value)
    return config


def _resolve_sql(text: Optional[str], base_dir: str) -> Optional[str]:
    """Like check_metric.load_sql, but @paths are relative to the config file."""
    if text and text.startswith("@") and not os.path.isabs(text[1:]):
        text = "@" + os.path.join(base_dir, text[1:])
    return check_metric.load_sql(text)


# --------------------------------------------------------------------------- #
# Running
# --------------------------------------------------------------------------- #
def run_batch(config: dict, client, base_dir: str = ".") -> list[BatchItem]:
    """Run every check in the config. A failing query does not stop the others."""
    items = []
    for spec in config["checks"]:
        metric = spec["metric"]
        try:
            claimed = float(spec["claimed"])
            tolerance = check_metric.parse_tolerance(str(spec.get("tolerance", "0")), claimed)
            result = check_metric.check_metric(
                metric=metric,
                sql=_resolve_sql(spec["sql"], base_dir),
                claimed=claimed,
                tolerance=tolerance,
                client=client,
                cross_check_sql=_resolve_sql(spec.get("cross_check_sql"), base_dir),
                rows_sql=_resolve_sql(spec.get("rows_sql"), base_dir),
                agg=spec.get("agg"),
                column=spec.get("column"),
            )
            items.append(BatchItem(metric=metric, result=result))
        except Exception as exc:  # noqa: BLE001 - record and keep going
            items.append(BatchItem(metric=metric, error=str(exc)))
    return items


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def format_summary(items: list[BatchItem]) -> str:
    """One line per metric, then totals."""
    rows = [("METRIC", "RESULT", "ACTUAL", "CLAIMED", "DIFF", "CROSS-CHECK")]
    for item in items:
        if item.result is None:
            rows.append((item.metric, "ERROR", "-", "-", "-", "-"))
            continue
        c = item.result.comparison
        x = item.result.cross_check
        cross = "none" if x is None else ("agrees" if x.agrees else "DISAGREES")
        rows.append(
            (
                item.metric,
                "MATCH" if c.matches else "MISMATCH",
                check_metric._fmt(c.actual),
                check_metric._fmt(c.claimed),
                check_metric._fmt(c.difference),
                cross,
            )
        )

    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows]

    passed = sum(1 for i in items if i.passed)
    errors = sum(1 for i in items if i.error)
    failed = len(items) - passed - errors
    lines.append("")
    lines.append(f"{len(items)} checks: {passed} passed, {failed} failed, {errors} errors")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run every metric check in a JSON config.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("config", help="path to the JSON config")
    parser.add_argument("--project", help="GCP project to bill queries to (overrides config)")
    parser.add_argument("--summary-only", action="store_true", help="skip per-metric reports")
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        client = check_metric.make_client(args.project or config.get("project"))
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    items = run_batch(config, client, base_dir=os.path.dirname(os.path.abspath(args.config)))

    if not args.summary_only:
        for item in items:
            if item.result is not None:
                print(check_metric.format_report(item.result))
            else:
                print(f"Metric:       {item.metric}\nResult:       ERROR\n  {item.error}")
            print()

    print(format_summary(items))

    if any(i.error for i in items):
        return 2
    return 0 if all(i.passed for i in items) else 1


if __name__ == "__main__":
    sys.exit(main())

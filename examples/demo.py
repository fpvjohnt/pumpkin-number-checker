"""
Demo: check two "dashboard" numbers against the BigQuery public dataset
bigquery-public-data.austin_bikeshare.bikeshare_trips.

Example 1 claims a number that should MATCH the data.
Example 2 claims a planted wrong number that the checker should catch.

Both claims are read from dashboard_claims.json next to this file, which
stands in for the dashboard or AI output we are validating. Edit that file to
try your own numbers.

Run from the project root (needs BigQuery credentials, see README):

    python examples/demo.py
    python examples/demo.py --project my-gcp-project
"""

from __future__ import annotations

import argparse
import json
import os
import sys

# Make `import check_metric` work when run as `python examples/demo.py`.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import check_metric  # noqa: E402

TABLE = "`bigquery-public-data.austin_bikeshare.bikeshare_trips`"

# The demo looks only at 2017 so the numbers stay stable as new trips are
# appended to the public table.
WHERE_2017 = "WHERE EXTRACT(YEAR FROM start_time) = 2017"

CLAIMS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard_claims.json")


def load_claims() -> dict:
    with open(CLAIMS_FILE, encoding="utf-8") as handle:
        return json.load(handle)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", help="GCP project to bill the queries to")
    args = parser.parse_args()

    claims = load_claims()
    client = check_metric.make_client(args.project)
    results = []

    # ---------------------------------------------------------------- #
    # Example 1: months with at least one trip in 2017. A full year of
    # service means the dashboard's "12" should MATCH.
    #   Method 1: COUNT(DISTINCT year-month) in SQL.
    #   Method 2: GROUP BY month in SQL, then count the rows in pandas.
    # ---------------------------------------------------------------- #
    results.append(
        check_metric.check_metric(
            metric="active_months_2017",
            sql=f"""
                SELECT COUNT(DISTINCT FORMAT_TIMESTAMP('%Y-%m', start_time))
                FROM {TABLE}
                {WHERE_2017}
            """,
            claimed=claims["active_months_2017"],
            client=client,
            rows_sql=f"""
                SELECT EXTRACT(MONTH FROM start_time) AS trip_month, COUNT(*) AS trips
                FROM {TABLE}
                {WHERE_2017}
                GROUP BY trip_month
            """,
            agg="count",
        )
    )

    # ---------------------------------------------------------------- #
    # Example 2: total trips in 2017. The claim in dashboard_claims.json is
    # a planted round number; the checker should report MISMATCH.
    #   Method 1: COUNT(*).
    #   Method 2: COUNT(DISTINCT trip_id) - if these disagree there are
    #             duplicate trip ids, which is itself a data-quality finding.
    # ---------------------------------------------------------------- #
    results.append(
        check_metric.check_metric(
            metric="total_trips_2017",
            sql=f"SELECT COUNT(*) FROM {TABLE} {WHERE_2017}",
            claimed=claims["total_trips_2017"],
            client=client,
            cross_check_sql=f"SELECT COUNT(DISTINCT trip_id) FROM {TABLE} {WHERE_2017}",
        )
    )

    for result in results:
        print(check_metric.format_report(result))
        print()

    match_ok = results[0].passed
    planted_caught = not results[1].comparison.matches
    print(f"Example 1 matched as expected:     {'yes' if match_ok else 'NO'}")
    print(f"Example 2 planted error was caught: {'yes' if planted_caught else 'NO'}")
    return 0 if (match_ok and planted_caught) else 1


if __name__ == "__main__":
    sys.exit(main())

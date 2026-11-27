"""
Tests for check_metric.py. BigQuery is replaced by a fake client so the
suite runs offline, with no credentials and no billing.

Run from the project root:  pytest
"""

from __future__ import annotations

import os
import sys

import pandas as pd
import pytest
from google.cloud.bigquery.table import Row  # the real row type, built locally

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import check_metric  # noqa: E402

TABLE = "`bigquery-public-data.austin_bikeshare.bikeshare_trips`"


# --------------------------------------------------------------------------- #
# Fake BigQuery client
# --------------------------------------------------------------------------- #
def make_rows(columns: list[str], values: list[tuple]) -> list[Row]:
    """Build real google.cloud.bigquery Row objects without any network."""
    index = {name: i for i, name in enumerate(columns)}
    return [Row(v, index) for v in values]


class FakeJob:
    def __init__(self, rows):
        self._rows = rows

    def result(self):
        return iter(self._rows)


class FakeClient:
    """Maps SQL text -> rows. Records every query so tests can assert on them."""

    def __init__(self, responses: dict[str, list[Row]]):
        self.responses = responses
        self.queries: list[str] = []

    def query(self, sql: str) -> FakeJob:
        self.queries.append(sql)
        if sql not in self.responses:
            raise AssertionError(f"unexpected SQL: {sql}")
        return FakeJob(self.responses[sql])


# --------------------------------------------------------------------------- #
# compare() and tolerance parsing
# --------------------------------------------------------------------------- #
def test_compare_exact_match():
    c = check_metric.compare(actual=100, claimed=100)
    assert c.matches
    assert c.difference == 0
    assert c.pct_difference == 0


def test_compare_mismatch_reports_difference_and_percent():
    c = check_metric.compare(actual=110, claimed=100)
    assert not c.matches
    assert c.difference == 10
    assert c.pct_difference == pytest.approx(10.0)


def test_compare_within_absolute_tolerance():
    assert check_metric.compare(actual=103, claimed=100, tolerance=5).matches
    assert not check_metric.compare(actual=106, claimed=100, tolerance=5).matches


def test_compare_claimed_zero_has_no_percent():
    c = check_metric.compare(actual=5, claimed=0)
    assert c.pct_difference is None
    assert not c.matches


def test_compare_rejects_negative_tolerance():
    with pytest.raises(ValueError):
        check_metric.compare(actual=1, claimed=1, tolerance=-1)


def test_parse_tolerance_absolute_and_percent():
    assert check_metric.parse_tolerance("5", claimed=1000) == 5
    assert check_metric.parse_tolerance("2%", claimed=1000) == pytest.approx(20)
    assert check_metric.parse_tolerance(" 0 ", claimed=1000) == 0
    with pytest.raises(ValueError):
        check_metric.parse_tolerance("-1%", claimed=1000)


# --------------------------------------------------------------------------- #
# Query helpers
# --------------------------------------------------------------------------- #
def test_run_scalar_query_returns_float():
    sql = f"SELECT COUNT(*) FROM {TABLE}"
    client = FakeClient({sql: make_rows(["f0_"], [(1234,)])})
    assert check_metric.run_scalar_query(client, sql) == 1234.0
    assert client.queries == [sql]


@pytest.mark.parametrize(
    "columns, rows",
    [
        (["a"], []),  # no rows
        (["a"], [(1,), (2,)]),  # too many rows
        (["a", "b"], [(1, 2)]),  # too many columns
        (["a"], [(None,)]),  # NULL result
    ],
)
def test_run_scalar_query_rejects_non_scalar_results(columns, rows):
    client = FakeClient({"q": make_rows(columns, rows)})
    with pytest.raises(ValueError):
        check_metric.run_scalar_query(client, "q")


def test_run_rows_query_builds_dataframe():
    rows = make_rows(["trip_id", "duration_minutes"], [("a", 10), ("b", 20), ("a", 5)])
    client = FakeClient({"q": rows})
    frame = check_metric.run_rows_query(client, "q")
    assert list(frame.columns) == ["trip_id", "duration_minutes"]
    assert len(frame) == 3
    assert frame["duration_minutes"].sum() == 35


# --------------------------------------------------------------------------- #
# pandas recompute
# --------------------------------------------------------------------------- #
def test_recompute_in_pandas_aggregations():
    frame = pd.DataFrame({"trip_id": ["a", "b", "a"], "duration_minutes": [10, 20, 5]})
    rc = check_metric.recompute_in_pandas
    assert rc(frame, "count") == 3
    assert rc(frame, "count_distinct", "trip_id") == 2
    assert rc(frame, "sum", "duration_minutes") == 35
    assert rc(frame, "mean", "duration_minutes") == pytest.approx(35 / 3)
    assert rc(frame, "min", "duration_minutes") == 5
    assert rc(frame, "max", "duration_minutes") == 20
    # default column is the first one
    assert rc(frame, "count_distinct") == 2


def test_recompute_in_pandas_empty_frame():
    empty = pd.DataFrame()
    assert check_metric.recompute_in_pandas(empty, "count") == 0
    assert check_metric.recompute_in_pandas(empty, "sum") == 0
    with pytest.raises(ValueError):
        check_metric.recompute_in_pandas(empty, "mean")


def test_recompute_in_pandas_unknown_aggregation():
    with pytest.raises(ValueError):
        check_metric.recompute_in_pandas(pd.DataFrame({"x": [1]}), "median")


# --------------------------------------------------------------------------- #
# check_metric(): the two methods together
# --------------------------------------------------------------------------- #
def test_check_metric_match_with_sql_cross_check():
    sql = f"SELECT COUNT(*) FROM {TABLE}"
    alt = f"SELECT COUNT(DISTINCT trip_id) FROM {TABLE}"
    client = FakeClient({sql: make_rows(["n"], [(500,)]), alt: make_rows(["n"], [(500,)])})

    result = check_metric.check_metric("total_trips", sql, claimed=500, client=client, cross_check_sql=alt)

    assert result.comparison.matches
    assert result.cross_check is not None and result.cross_check.agrees
    assert result.passed
    assert client.queries == [sql, alt]


def test_check_metric_catches_planted_wrong_number():
    sql = f"SELECT COUNT(*) FROM {TABLE}"
    alt = f"SELECT COUNT(DISTINCT trip_id) FROM {TABLE}"
    client = FakeClient({sql: make_rows(["n"], [(500,)]), alt: make_rows(["n"], [(500,)])})

    result = check_metric.check_metric("total_trips", sql, claimed=600, client=client, cross_check_sql=alt)

    assert not result.comparison.matches
    assert result.comparison.difference == -100
    assert result.comparison.pct_difference == pytest.approx(-16.6667, abs=1e-3)
    assert result.cross_check.agrees  # the data is fine; the claim is wrong
    assert not result.passed


def test_check_metric_flags_disagreeing_methods_even_when_claim_matches():
    # Dashboard matches COUNT(*), but COUNT(DISTINCT id) is lower: duplicates.
    sql = f"SELECT COUNT(*) FROM {TABLE}"
    alt = f"SELECT COUNT(DISTINCT trip_id) FROM {TABLE}"
    client = FakeClient({sql: make_rows(["n"], [(500,)]), alt: make_rows(["n"], [(480,)])})

    result = check_metric.check_metric("total_trips", sql, claimed=500, client=client, cross_check_sql=alt)

    assert result.comparison.matches
    assert not result.cross_check.agrees
    assert result.cross_check.method_two == 480
    assert not result.passed


def test_check_metric_pandas_cross_check():
    sql = f"SELECT SUM(duration_minutes) FROM {TABLE}"
    rows_sql = f"SELECT duration_minutes FROM {TABLE}"
    client = FakeClient(
        {
            sql: make_rows(["total"], [(35,)]),
            rows_sql: make_rows(["duration_minutes"], [(10,), (20,), (5,)]),
        }
    )

    result = check_metric.check_metric(
        "total_minutes", sql, claimed=35, client=client, rows_sql=rows_sql, agg="sum", column="duration_minutes"
    )

    assert result.passed
    assert result.cross_check.method_two == 35
    assert "pandas sum over 3 pulled rows" in result.cross_check.description


def test_check_metric_without_second_method_has_no_cross_check():
    sql = "SELECT 1"
    client = FakeClient({sql: make_rows(["x"], [(1,)])})
    result = check_metric.check_metric("one", sql, claimed=1, client=client)
    assert result.cross_check is None
    assert result.passed  # matches, but the report will say the cross-check is missing
    assert "NONE" in check_metric.format_report(result)


def test_check_metric_rejects_both_second_methods():
    client = FakeClient({})
    with pytest.raises(ValueError):
        check_metric.check_metric("m", "a", 1, client=client, cross_check_sql="b", rows_sql="c", agg="sum")
    with pytest.raises(ValueError):
        check_metric.check_metric("m", "a", 1, client=client, rows_sql="c")  # agg missing


# --------------------------------------------------------------------------- #
# Report formatting
# --------------------------------------------------------------------------- #
def test_format_report_mismatch_text():
    comparison = check_metric.compare(actual=450000, claimed=500000)
    cross = check_metric.CrossCheck("alternative SQL", 450000, 450000, True)
    report = check_metric.format_report(check_metric.CheckResult("total_trips", comparison, cross))
    assert "MISMATCH" in report
    assert "actual:     450,000" in report
    assert "claimed:    500,000" in report
    assert "difference: -50,000" in report
    assert "-10.0000%" in report
    assert "AGREES" in report


# --------------------------------------------------------------------------- #
# Command line, end to end with the fake client injected
# --------------------------------------------------------------------------- #
def test_main_exit_codes(monkeypatch, capsys, tmp_path):
    sql = f"SELECT COUNT(*) FROM {TABLE}"
    alt = f"SELECT COUNT(DISTINCT trip_id) FROM {TABLE}"
    client = FakeClient({sql: make_rows(["n"], [(500,)]), alt: make_rows(["n"], [(500,)])})
    monkeypatch.setattr(check_metric, "make_client", lambda project=None: client)

    # SQL supplied via an @file argument.
    sql_file = tmp_path / "metric.sql"
    sql_file.write_text(sql, encoding="utf-8")

    common = ["--metric", "total_trips", "--sql", f"@{sql_file}", "--cross-check-sql", alt]

    assert check_metric.main(common + ["--claimed", "500"]) == 0
    assert "MATCH" in capsys.readouterr().out

    assert check_metric.main(common + ["--claimed", "600"]) == 1
    assert "MISMATCH" in capsys.readouterr().out

    # 1% tolerance: 505 claimed vs 500 actual is within 5.05
    assert check_metric.main(common + ["--claimed", "505", "--tolerance", "1%"]) == 0


def test_main_reports_query_errors_with_exit_2(monkeypatch, capsys):
    class ExplodingClient:
        def query(self, sql):
            raise RuntimeError("403 Access Denied")

    monkeypatch.setattr(check_metric, "make_client", lambda project=None: ExplodingClient())
    code = check_metric.main(["--metric", "m", "--sql", "SELECT 1", "--claimed", "1"])
    assert code == 2
    assert "403 Access Denied" in capsys.readouterr().err

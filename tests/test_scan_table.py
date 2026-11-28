"""
Tests for scan_table.py. BigQuery is faked: the schema comes from real
SchemaField objects and every profiling query is answered from a dict, so the
suite runs offline with no credentials.
"""

from __future__ import annotations

import os
import sys

import pytest
from google.cloud.bigquery import SchemaField

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import check_metric  # noqa: E402
import scan_table  # noqa: E402
from test_check_metric import FakeClient, make_rows  # noqa: E402

TABLE = "proj.ds.trips"
PROFILE_COLS = ["row_count", "null_count", "distinct_count", "min_value", "max_value", "numeric_like_count"]


class FakeTable:
    def __init__(self, schema):
        self.schema = schema


class SchemaFakeClient(FakeClient):
    """FakeClient that also answers get_table() with a schema."""

    def __init__(self, schema, responses):
        super().__init__(responses)
        self._schema = schema

    def get_table(self, table):
        return FakeTable(self._schema)


def profile_rows(row_count, null_count, distinct_count, min_value, max_value, numeric_like=None):
    return make_rows(PROFILE_COLS, [(row_count, null_count, distinct_count, min_value, max_value, numeric_like)])


def build_client(columns: dict, where=None, extra: dict | None = None) -> SchemaFakeClient:
    """columns: name -> (type, profile_rows). extra: more SQL -> rows."""
    schema = [SchemaField(name, col_type) for name, (col_type, _) in columns.items()]
    responses = {
        scan_table.profile_sql(TABLE, name, col_type, where): rows for name, (col_type, rows) in columns.items()
    }
    responses.update(extra or {})
    return SchemaFakeClient(schema, responses)


# --------------------------------------------------------------------------- #
# Each warning type
# --------------------------------------------------------------------------- #
def test_amount_column_outside_time_of_day_is_flagged():
    client = build_client(
        {"duration_minutes": ("FLOAT", profile_rows(100, 0, 90, 1.0, 1440.0))},
        extra={
            scan_table.sum_sql(TABLE, "duration_minutes"): make_rows(["s"], [(5000.0,)]),
            scan_table.rows_sql(TABLE, "duration_minutes"): make_rows(["duration_minutes"], [(5000.0,)]),
        },
    )
    result = scan_table.scan_table(client, TABLE)
    kinds = [w.kind for w in result.warnings]
    assert kinds == ["amount_as_time"]
    assert "duration_minutes" in result.warnings[0].message
    assert "Number" in result.warnings[0].fix


def test_amount_column_inside_time_of_day_is_not_flagged():
    # A column called "minute" holding 0..59 could be a real time part; say nothing.
    client = build_client(
        {"start_minute": ("INTEGER", profile_rows(100, 0, 60, 0, 59))},
        extra={
            scan_table.sum_sql(TABLE, "start_minute"): make_rows(["s"], [(3000,)]),
            scan_table.rows_sql(TABLE, "start_minute"): make_rows(["start_minute"], [(3000,)]),
        },
    )
    assert scan_table.scan_table(client, TABLE).warnings == []


def test_duplicate_ids_are_flagged():
    client = build_client({"trip_id": ("STRING", profile_rows(100, 0, 95, "a", "z", numeric_like=0))})
    result = scan_table.scan_table(client, TABLE)
    assert [w.kind for w in result.warnings] == ["duplicate_ids"]
    assert "5 duplicate values" in result.warnings[0].message


def test_numeric_as_string_is_flagged_for_measures_and_ids():
    client = build_client(
        {
            "price": ("STRING", profile_rows(100, 0, 50, "1.5", "99", numeric_like=100)),
            "bike_id": ("STRING", profile_rows(100, 0, 100, "1", "999", numeric_like=100)),
            "name": ("STRING", profile_rows(100, 0, 100, "a", "z", numeric_like=3)),
        }
    )
    result = scan_table.scan_table(client, TABLE)
    by_column = {w.column: w for w in result.warnings}
    assert set(by_column) == {"price", "bike_id"}
    assert "sorting is alphabetical" in by_column["price"].message
    assert "fine for an identifier" in by_column["bike_id"].message


def test_high_nulls_are_flagged_above_20_percent():
    client = build_client(
        {
            "end_station": ("STRING", profile_rows(100, 25, 10, "a", "z", numeric_like=0)),
            "start_station": ("STRING", profile_rows(100, 20, 10, "a", "z", numeric_like=0)),
        }
    )
    result = scan_table.scan_table(client, TABLE)
    assert [(w.kind, w.column) for w in result.warnings] == [("high_nulls", "end_station")]
    assert "25% NULL" in result.warnings[0].message


def test_clean_table_produces_no_warnings():
    client = build_client(
        {
            "trip_id": ("STRING", profile_rows(100, 0, 100, "a1", "z9", numeric_like=0)),
            "started_at": ("TIMESTAMP", profile_rows(100, 0, 100, "2017-01-01", "2017-12-31")),
            "station": ("STRING", profile_rows(100, 5, 12, "Alpha", "Zulu", numeric_like=0)),
            "active": ("BOOLEAN", profile_rows(100, 0, 2, None, None)),
        }
    )
    result = scan_table.scan_table(client, TABLE)
    assert result.warnings == []
    assert len(result.profiles) == 4
    assert result.sums == []
    report = scan_table.format_report(result)
    assert "4 columns scanned, 0 warnings" in report


# --------------------------------------------------------------------------- #
# Sum two ways, row limit, skipped columns, WHERE filter
# --------------------------------------------------------------------------- #
def test_sum_two_ways_agree_and_disagree():
    agree = build_client(
        {"total_amount": ("NUMERIC", profile_rows(3, 0, 3, 1, 3))},
        extra={
            scan_table.sum_sql(TABLE, "total_amount"): make_rows(["s"], [(6,)]),
            scan_table.rows_sql(TABLE, "total_amount"): make_rows(["total_amount"], [(1,), (2,), (3,)]),
        },
    )
    result = scan_table.scan_table(agree, TABLE)
    assert result.sums[0].sql_sum == 6 and result.sums[0].pandas_sum == 6 and result.sums[0].agrees
    assert "-> agree" in scan_table.format_report(result)

    disagree = build_client(
        {"total_amount": ("NUMERIC", profile_rows(3, 0, 3, 1, 3))},
        extra={
            scan_table.sum_sql(TABLE, "total_amount"): make_rows(["s"], [(7,)]),
            scan_table.rows_sql(TABLE, "total_amount"): make_rows(["total_amount"], [(1,), (2,), (3,)]),
        },
    )
    result = scan_table.scan_table(disagree, TABLE)
    assert result.sums[0].agrees is False
    assert "DISAGREE" in scan_table.format_report(result)


def test_row_limit_skips_pandas_pull():
    client = build_client(
        {"total_amount": ("INTEGER", profile_rows(5_000_000, 0, 10, 1, 100))},
        extra={scan_table.sum_sql(TABLE, "total_amount"): make_rows(["s"], [(123,)])},
    )
    result = scan_table.scan_table(client, TABLE, row_limit=1000)
    check = result.sums[0]
    assert check.sql_sum == 123 and check.pandas_sum is None and check.agrees is None
    assert "exceeds --row-limit" in check.skipped_reason
    assert scan_table.rows_sql(TABLE, "total_amount") not in client.queries


def test_where_filter_is_applied_to_every_query():
    where = "EXTRACT(YEAR FROM started_at) = 2017"
    client = build_client(
        {"qty": ("INTEGER", profile_rows(2, 0, 2, 4, 6))},
        where=where,
        extra={
            scan_table.sum_sql(TABLE, "qty", where): make_rows(["s"], [(10,)]),
            scan_table.rows_sql(TABLE, "qty", where): make_rows(["qty"], [(4,), (6,)]),
        },
    )
    result = scan_table.scan_table(client, TABLE, where=where)
    assert all(where in q for q in client.queries)
    assert result.sums[0].agrees


def test_unprofilable_columns_are_listed_not_queried():
    schema = [SchemaField("geo", "GEOGRAPHY"), SchemaField("tags", "STRING", mode="REPEATED")]
    client = SchemaFakeClient(schema, {})
    result = scan_table.scan_table(client, TABLE)
    assert result.profiles == [] and client.queries == []
    assert result.skipped == ["geo (GEOGRAPHY)", "tags (STRING, repeated)"]
    assert "Not profiled: geo (GEOGRAPHY), tags (STRING, repeated)" in scan_table.format_report(result)


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def test_main_exit_codes(monkeypatch, capsys):
    clean = build_client({"name": ("STRING", profile_rows(10, 0, 10, "a", "z", numeric_like=0))})
    monkeypatch.setattr(check_metric, "make_client", lambda project=None: clean)
    assert scan_table.main([TABLE]) == 0
    assert "0 warnings" in capsys.readouterr().out

    dirty = build_client({"order_id": ("STRING", profile_rows(10, 0, 8, "a", "z", numeric_like=0))})
    monkeypatch.setattr(check_metric, "make_client", lambda project=None: dirty)
    assert scan_table.main([TABLE]) == 1
    out = capsys.readouterr().out
    assert "[duplicate_ids]" in out and "1 warnings" in out

    class Exploding:
        def get_table(self, table):
            raise RuntimeError("404 Not found: Table")

    monkeypatch.setattr(check_metric, "make_client", lambda project=None: Exploding())
    assert scan_table.main([TABLE]) == 2
    assert "404 Not found" in capsys.readouterr().err

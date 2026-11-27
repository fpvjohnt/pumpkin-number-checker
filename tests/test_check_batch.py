"""
Tests for check_batch.py, offline with the same fake BigQuery client used in
test_check_metric.py.
"""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import check_batch  # noqa: E402
import check_metric  # noqa: E402
from test_check_metric import FakeClient, make_rows  # noqa: E402

COUNT_SQL = "SELECT COUNT(*) FROM t"
DISTINCT_SQL = "SELECT COUNT(DISTINCT id) FROM t"
SUM_SQL = "SELECT SUM(x) FROM t"
ROWS_SQL = "SELECT x FROM t"


def write_config(tmp_path, config: dict) -> str:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return str(path)


def fake_client() -> FakeClient:
    return FakeClient(
        {
            COUNT_SQL: make_rows(["n"], [(500,)]),
            DISTINCT_SQL: make_rows(["n"], [(500,)]),
            SUM_SQL: make_rows(["s"], [(35,)]),
            ROWS_SQL: make_rows(["x"], [(10,), (20,), (5,)]),
        }
    )


# --------------------------------------------------------------------------- #
# Config validation
# --------------------------------------------------------------------------- #
def test_load_config_applies_defaults_and_validates(tmp_path):
    path = write_config(
        tmp_path,
        {
            "defaults": {"tolerance": "1%"},
            "checks": [
                {"metric": "a", "sql": COUNT_SQL, "claimed": 500, "cross_check_sql": DISTINCT_SQL},
                {"metric": "b", "sql": SUM_SQL, "claimed": 35, "tolerance": "0", "rows_sql": ROWS_SQL, "agg": "sum"},
            ],
        },
    )
    config = check_batch.load_config(path)
    assert config["checks"][0]["tolerance"] == "1%"  # default applied
    assert config["checks"][1]["tolerance"] == "0"  # explicit value kept


@pytest.mark.parametrize(
    "checks, message",
    [
        ([], "non-empty"),
        ([{"metric": "a", "sql": "s"}], "missing required key 'claimed'"),
        ([{"metric": "a", "sql": "s", "claimed": 1, "bogus": 2}], "unknown keys"),
        ([{"metric": "a", "sql": "s", "claimed": 1}, {"metric": "a", "sql": "s", "claimed": 1}], "duplicate"),
        ([{"metric": "a", "sql": "s", "claimed": 1, "cross_check_sql": "x", "rows_sql": "y", "agg": "sum"}], "not both"),
        ([{"metric": "a", "sql": "s", "claimed": 1, "rows_sql": "y"}], "needs an agg"),
    ],
)
def test_load_config_rejects_bad_configs(tmp_path, checks, message):
    path = write_config(tmp_path, {"checks": checks})
    with pytest.raises(ValueError, match=message):
        check_batch.load_config(path)


def test_sql_files_resolve_relative_to_config(tmp_path):
    (tmp_path / "sql").mkdir()
    (tmp_path / "sql" / "count.sql").write_text(COUNT_SQL, encoding="utf-8")
    path = write_config(
        tmp_path,
        {"checks": [{"metric": "a", "sql": "@sql/count.sql", "claimed": 500, "cross_check_sql": DISTINCT_SQL}]},
    )
    client = fake_client()
    items = check_batch.run_batch(check_batch.load_config(path), client, base_dir=str(tmp_path))
    assert items[0].passed
    assert client.queries[0] == COUNT_SQL


# --------------------------------------------------------------------------- #
# Running and summarising
# --------------------------------------------------------------------------- #
def test_run_batch_mixed_results_and_summary():
    config = {
        "checks": [
            {"metric": "count_ok", "sql": COUNT_SQL, "claimed": 500, "cross_check_sql": DISTINCT_SQL},
            {"metric": "count_wrong", "sql": COUNT_SQL, "claimed": 600, "cross_check_sql": DISTINCT_SQL},
            {"metric": "sum_ok", "sql": SUM_SQL, "claimed": 35, "rows_sql": ROWS_SQL, "agg": "sum"},
            {"metric": "broken", "sql": "SELECT nope", "claimed": 1},
        ]
    }
    items = check_batch.run_batch(config, fake_client())

    assert [i.passed for i in items] == [True, False, True, False]
    assert items[3].error and "unexpected SQL" in items[3].error  # the query failed, others still ran

    summary = check_batch.format_summary(items)
    assert "count_wrong" in summary and "MISMATCH" in summary
    assert "broken" in summary and "ERROR" in summary
    assert "4 checks: 2 passed, 1 failed, 1 errors" in summary


def test_main_exit_codes(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(check_metric, "make_client", lambda project=None: fake_client())

    good = write_config(
        tmp_path, {"checks": [{"metric": "a", "sql": COUNT_SQL, "claimed": 500, "cross_check_sql": DISTINCT_SQL}]}
    )
    assert check_batch.main([good]) == 0
    out = capsys.readouterr().out
    assert "Metric:       a" in out and "1 checks: 1 passed" in out

    bad = write_config(
        tmp_path, {"checks": [{"metric": "a", "sql": COUNT_SQL, "claimed": 600, "cross_check_sql": DISTINCT_SQL}]}
    )
    assert check_batch.main([bad, "--summary-only"]) == 1
    out = capsys.readouterr().out
    assert "Metric:" not in out and "MISMATCH" in out

    errored = write_config(tmp_path, {"checks": [{"metric": "a", "sql": "SELECT nope", "claimed": 1}]})
    assert check_batch.main([errored]) == 2

    invalid = write_config(tmp_path, {"checks": []})
    assert check_batch.main([invalid]) == 2
    assert "ERROR" in capsys.readouterr().err


def test_main_project_flag_overrides_config(monkeypatch, tmp_path):
    seen = {}

    def capture(project=None):
        seen["project"] = project
        return fake_client()

    monkeypatch.setattr(check_metric, "make_client", capture)
    path = write_config(
        tmp_path,
        {"project": "from-config", "checks": [{"metric": "a", "sql": COUNT_SQL, "claimed": 500}]},
    )
    check_batch.main([path])
    assert seen["project"] == "from-config"
    check_batch.main([path, "--project", "from-flag"])
    assert seen["project"] == "from-flag"

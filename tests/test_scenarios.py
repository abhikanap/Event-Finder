"""Every catalogue scenario passes offline, and the runner writes its results."""
import json

import pytest

from event_finder import tracking
from scenarios import runner
from scenarios.catalog import BY_ID, SCENARIOS


def test_catalog_shape():
    assert len(SCENARIOS) >= 14
    for spec in SCENARIOS:
        assert spec.id and spec.title and spec.criteria and spec.expect and spec.actors
        assert spec.phase in (1, 2, 3)
        assert set(spec.actors) <= {"alex", "maya", "jordan", "sam"}
    assert {spec.phase for spec in SCENARIOS} == {1, 2, 3}


@pytest.mark.parametrize("scenario_id", [spec.id for spec in SCENARIOS])
def test_scenario_passes(scenario_id):
    row = runner.run_one(BY_ID[scenario_id], tracking.Activity(f"pytest-{scenario_id}", suite=True))
    assert row["error"] == ""
    assert row["expectation_failures"] == []
    assert row["passed"]


def test_check_reports_mismatches():
    spec = BY_ID["change-vote"]
    failures = runner.check(spec, {"ballot_replaced": False})
    assert any(f.startswith("ballot_replaced") for f in failures)
    assert any("<missing>" in f for f in failures)


def test_runner_writes_suite_json(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "PUBLISHED", tmp_path / "published")
    summary = runner.run_suite(["brooklyn-park", "retried-send"])
    assert (summary["n"], summary["passed"], summary["failed"], summary["pass_rate"]) == (2, 2, 0, 1.0)
    saved = json.loads(open(summary["file"], encoding="utf-8").read())
    assert [row["id"] for row in saved["rows"]] == ["brooklyn-park", "retried-send"]
    assert (tmp_path / "published" / "latest.json").exists()
    assert summary["file"].startswith(str(tracking.RUNS))


def test_runner_rejects_unknown_ids():
    with pytest.raises(SystemExit):
        runner.run_suite(["no-such-scenario"], publish=False)


def test_main_exit_code(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(runner, "PUBLISHED", tmp_path / "published")
    assert runner.main(["cost-filter"]) == 0
    assert "[1/1] PASS cost-filter" in capsys.readouterr().out

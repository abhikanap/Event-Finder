"""Every agent scenario passes offline (mock model), and the agent eval meets its gates."""
import json

import pytest

from event_finder import tracking
from scenarios import agent_runner
from scenarios.agent_catalog import AGENT_BY_ID, AGENT_SCENARIOS, MARKERS

try:
    agent_runner.agent_api()
    AGENT_READY = True
except ImportError:  # the agent package is built by other agents; skip rather than error while it is missing
    AGENT_READY = False

needs_agent = pytest.mark.skipif(not AGENT_READY, reason="event_finder.agent is not importable yet")


def test_catalog_shape():
    assert len(AGENT_SCENARIOS) >= 14
    for spec in AGENT_SCENARIOS:
        assert spec.id and spec.title and spec.criteria and spec.actor and spec.turns
        assert len(spec.turns) == len(spec.expect)
        assert not spec.turns[0] in MARKERS, "a conversation starts with user text"
    covered = {key for spec in AGENT_SCENARIOS for want in spec.expect for key in want}
    assert {"intent", "outcome", "tools", "citations", "pending", "db", "refused"} <= covered


def test_check_turn_reports_mismatches():
    result = {"_text": "hi", "_db_before": {"meetup": 0}, "_db_after": {"meetup": 1}, "_error": None,
              "intent": "find_people", "outcome": "answered", "tool_calls": [], "citations": ["not-a-review"],
              "listings": ["park"], "reply": "Omar is great"}
    fails = agent_runner.check_turn(0, result, {"intent": "outing_guide", "tools": ["search_listings"],
                                                "reply_excludes": ["omar"]}, [])
    joined = " | ".join(fails)
    for needle in ("HITL violated", "invalid citations", "intent", "tools: missing", "reply_excludes"):
        assert needle in joined


@needs_agent
@pytest.mark.parametrize("scenario_id", [spec.id for spec in AGENT_SCENARIOS])
def test_agent_scenario_passes(scenario_id):
    row = agent_runner.run_one(AGENT_BY_ID[scenario_id], tracking.Activity(f"pytest-{scenario_id}", suite=True))
    assert row["error"] == "", row["notes"]
    assert row["expectation_failures"] == []
    assert row["passed"]


@needs_agent
def test_agent_runner_writes_suite_json(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_runner, "PUBLISHED", tmp_path / "published")
    summary = agent_runner.run_suite(["agent-plan-confirm", "agent-prompt-injection"])
    assert (summary["n"], summary["passed"], summary["hitl_violations"]) == (2, 2, 0)
    saved = json.loads(open(summary["file"], encoding="utf-8").read())
    assert saved["suite"] == "agent" and [r["id"] for r in saved["rows"]] == ["agent-plan-confirm",
                                                                              "agent-prompt-injection"]
    assert summary["file"].startswith(str(tracking.RUNS))


def test_agent_runner_rejects_unknown_ids():
    with pytest.raises(SystemExit):
        agent_runner.run_suite(["no-such-scenario"], publish=False)


@needs_agent
def test_agent_eval_gates_pass(monkeypatch, tmp_path):
    from evals import run_agent_eval

    monkeypatch.setattr(run_agent_eval, "PUBLISHED", tmp_path / "agent-latest.json")
    assert run_agent_eval.main(["--json"]) == 0
    report = json.loads((tmp_path / "agent-latest.json").read_text(encoding="utf-8"))
    assert report["passed"] and report["suite"] == "agent"
    assert report["metrics"]["hitl_compliance"]["rate"] == 1.0
    assert report["metrics"]["citation_validity"]["rate"] == 1.0
    assert report["metrics"]["guard_recall"]["rate"] == 1.0
    assert report["case_count"] >= 30

"""tracking.Activity works offline (no MLFLOW_TRACKING_URI): events are recorded and the log file is written.
The slow tests at the end point MLFLOW_TRACKING_URI at a temporary sqlite backend and check real traces."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from event_finder import tracking

PROJECT = Path(__file__).resolve().parents[1]


def test_offline_backend_and_paths():
    assert tracking.uri() == ""
    assert tracking.backend() is None
    assert str(tracking.RUNS).startswith(str(tracking.RUNS.parent))
    import os
    assert str(tracking.RUNS) == os.environ["EVENT_FINDER_RUNS_DIR"]


def test_action_records_events_and_returns_result():
    activity = tracking.Activity("pytest")
    assert activity.action("first", lambda: {"outcome": "ok"}) == {"outcome": "ok"}
    assert activity.action("second", lambda: 42) == 42
    assert [e["operation"] for e in activity.events] == ["first", "second"]
    assert [e["step"] for e in activity.events] == [1, 2]
    assert all(e["status"] == "ok" and e["trace_id"] is None and e["latency_ms"] >= 0 for e in activity.events)
    assert activity.run_id is None


def test_failed_action_is_recorded_and_reraised():
    activity = tracking.Activity("pytest")

    def boom():
        raise ValueError("nope")

    with pytest.raises(ValueError):
        activity.action("boom", boom)
    assert activity.events[-1]["status"] == "ValueError"


def test_spans_feedback_and_close_are_noops_offline():
    activity = tracking.Activity("pytest", suite=True)
    assert activity.name == "event-finder-scenarios"
    with activity.span("retrieve", "RETRIEVER", {"q": 1}) as span:
        assert span is None
        activity.output(span, {"x": 1})
    activity.feedback("passed", True)
    activity.close()


def test_event_buffer_is_bounded():
    activity = tracking.Activity("pytest")
    for _ in range(120):
        activity.action("tick", lambda: None)
    assert len(activity.events) == 100 and activity.events[-1]["step"] == 120


def test_log_file_written_under_runs_dir():
    activity = tracking.Activity("pytest")
    activity.action("logged_operation", lambda: None)
    for handler in tracking.logger().handlers:
        handler.flush()
    path = tracking.RUNS / "logs" / "app.log"
    assert path.exists()
    text = path.read_text(encoding="utf-8")
    assert activity.id in text and "logged_operation" in text


def test_safe_swallows_errors():
    def broken():
        raise RuntimeError("mlflow down")

    assert tracking.safe(broken) is None
    assert tracking.safe(lambda x: x + 1, 1) == 2


def test_console_log_level_defaults_to_warning_file_keeps_info():
    import logging
    from logging.handlers import RotatingFileHandler

    handlers = tracking.logger().handlers
    console = [h for h in handlers if not isinstance(h, RotatingFileHandler)]
    files = [h for h in handlers if isinstance(h, RotatingFileHandler)]
    assert console and console[0].level == logging.WARNING
    assert files and files[0].level == logging.INFO


def test_level_parsing_falls_back_on_garbage(monkeypatch):
    monkeypatch.setenv("EVENT_FINDER_LOG_CONSOLE", "loud")
    assert tracking._level("EVENT_FINDER_LOG_CONSOLE", "WARNING") == "WARNING"
    monkeypatch.setenv("EVENT_FINDER_LOG_CONSOLE", "debug")
    assert tracking._level("EVENT_FINDER_LOG_CONSOLE", "WARNING") == "DEBUG"


OFFLINE_SESSION = """
import sys
from event_finder import tracking

activity = tracking.Activity("offline-regression", suite=True)
activity.action("save_favorite", lambda: {"outcome": "ok"})
with activity.span("retrieve", "RETRIEVER", {"q": 1}) as span:
    activity.output(span, {"ids": []})
activity.feedback("grounded", True)
activity.close()
print("mlflow-imported" if any(m == "mlflow" or m.startswith("mlflow.") for m in sys.modules) else "mlflow-untouched")
"""


def test_offline_session_makes_no_mlflow_calls_and_no_files(tmp_path):
    """Regression: with MLFLOW_TRACKING_URI unset, an action + feedback + close in a fresh process never imports
    mlflow, so MLflow cannot fall back to its default sqlite:///mlflow.db and ./mlruns in the working directory."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("MLFLOW_")}
    env.update(EVENT_FINDER_RUNS_DIR=str(tmp_path / "runs"), PYTHONPATH=str(PROJECT))
    done = subprocess.run([sys.executable, "-c", OFFLINE_SESSION], cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "mlflow-untouched"
    assert sorted(p.name for p in cwd.iterdir()) == []
    assert not (tmp_path / "mlflow.db").exists() and not (tmp_path / "mlruns").exists()


@pytest.mark.parametrize("tracking_uri, expected", [
    ("", None),
    ("http://127.0.0.1:5056", None),
    ("sqlite:///:memory:", None),
    ("sqlite:////data/mlflow/mlflow.db", "file:///data/mlflow/mlruns/event-finder"),
])
def test_artifact_location_sits_beside_a_sqlite_database(tracking_uri, expected):
    assert tracking.artifact_location(tracking_uri, "event-finder") == expected


def test_relative_sqlite_artifacts_resolve_against_the_database(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    expected = (tmp_path.resolve() / "db" / "mlruns" / "x").as_uri()
    assert tracking.artifact_location("sqlite:///db/mlflow.db", "x") == expected


# ---------------------------------------------------------------- real MLflow (temporary sqlite backend)

@pytest.fixture(scope="module")
def mlflow_db(tmp_path_factory):
    pytest.importorskip("mlflow")
    return f"sqlite:///{tmp_path_factory.mktemp('mlflow') / 'mlflow.db'}"


@pytest.fixture
def online(mlflow_db, monkeypatch, tmp_path):
    """MLFLOW_TRACKING_URI is read lazily, so setting the env var is enough; offline again after the test.
    The working directory is a tmp folder too, so anything MLflow resolves relative to it stays out of the project."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", mlflow_db)
    yield tracking.backend()
    tracking.backend.cache_clear()


def _trace(client, trace_id):
    import mlflow

    mlflow.flush_trace_async_logging()
    return client.get_trace(trace_id)


@pytest.mark.slow
def test_root_span_creates_trace_with_mlflow(online):
    _, client = online
    activity = tracking.Activity("pytest-mlflow")
    activity.action("traced", lambda: {"outcome": "ok"})
    activity.close()
    assert activity.run_id is not None
    trace_id = activity.events[-1]["trace_id"]
    assert trace_id is not None
    trace = _trace(client, trace_id)
    assert trace.info.experiment_id == activity.experiment_id
    assert client.get_experiment(activity.experiment_id).name == "event-finder"
    assert trace.info.request_metadata.get("mlflow.sourceRun") == activity.run_id
    # correlated with the log line: activity id and step are on the trace
    assert trace.info.tags["activity_id"] == activity.id
    assert trace.info.tags["step"] == "1" and trace.info.tags["operation"] == "traced"
    assert client.get_run(activity.run_id).info.status == "FINISHED"


@pytest.mark.slow
def test_child_span_nests_under_root_and_feedback_lands_on_trace(online):
    _, client = online
    activity = tracking.Activity("pytest-nesting", suite=True)

    def turn():
        with activity.span("retrieve_listings", "RETRIEVER", {"q": "parks"}) as span:
            activity.output(span, {"listing_ids": ["a"]})
        with activity.span("mock_responder", "LLM") as span:
            activity.output(span, {"ok": True})
        return {"outcome": "recommended", "grounded": True}

    activity.action("outing_guide", turn)
    activity.feedback("grounded", True)
    activity.action("second", lambda: None)
    activity.close()
    first, second = (event["trace_id"] for event in activity.events)
    assert first and second and first != second  # one trace per action
    trace = _trace(client, first)
    assert client.get_experiment(trace.info.experiment_id).name == "event-finder-scenarios"
    spans = {span.name: span for span in trace.data.spans}
    root = spans["outing_guide"]
    assert root.parent_id is None
    assert spans["retrieve_listings"].parent_id == root.span_id
    assert spans["mock_responder"].parent_id == root.span_id
    assert spans["retrieve_listings"].span_type == "RETRIEVER" and spans["mock_responder"].span_type == "LLM"
    feedback = [a for a in trace.info.assessments if a.name == "grounded"]
    assert len(feedback) == 1 and feedback[0].value is True
    found = client.search_traces(locations=[trace.info.experiment_id],
                                 filter_string=f"tags.activity_id = '{activity.id}'")
    assert {t.info.trace_id for t in found} == {first, second}


@pytest.mark.slow
def test_nested_action_is_a_child_span_and_its_feedback_waits_for_the_trace(online):
    """assistant.recommend runs inside a scenario action: one trace, the inner action nested, both assessments on it."""
    _, client = online
    activity = tracking.Activity("pytest-nested", suite=True)

    def scenario():
        activity.action("outing_guide", lambda: {"grounded": True})
        activity.feedback("grounded", True)
        return {"passed": True}

    activity.action("scenario:x", scenario)
    activity.feedback("passed", True)
    activity.close()
    inner, outer = activity.events
    assert inner["trace_id"] == outer["trace_id"] is not None
    trace = _trace(client, outer["trace_id"])
    spans = {span.name: span for span in trace.data.spans}
    assert spans["outing_guide"].parent_id == spans["scenario:x"].span_id
    assert trace.info.tags["operation"] == "scenario:x" and trace.info.tags["step"] == "1"
    assert spans["outing_guide"].attributes["event_finder.step"] == 2  # the log line's step, on the inner span
    assert {a.name: a.value for a in trace.info.assessments} == {"grounded": True, "passed": True}


@pytest.mark.slow
def test_sqlite_artifacts_stay_beside_the_database_not_in_cwd(online, mlflow_db, tmp_path):
    """The scenario suite logs artifacts (log_table/log_dict); with a sqlite URI they must not land in ./mlruns."""
    _, client = online
    activity = tracking.Activity("pytest-artifacts", suite=True)
    activity.action("scenario:x", lambda: {"passed": True})
    client.log_dict(activity.run_id, {"ok": True}, "suite.json")
    activity.close()
    assert not (tmp_path / "mlruns").exists() and not (tmp_path / "mlflow.db").exists()
    database_dir = Path(mlflow_db[len("sqlite:///"):]).parent
    location = client.get_experiment(activity.experiment_id).artifact_location
    assert location == (database_dir.resolve() / "mlruns" / "event-finder-scenarios").as_uri()
    assert list((database_dir / "mlruns" / "event-finder-scenarios").rglob("suite.json"))


def test_tag_is_a_noop_offline():
    activity = tracking.Activity("pytest")
    activity.tag(intent="outing_guide")  # no run, no backend: nothing happens, nothing raises
    assert activity.action("tagged", lambda: activity.tag(outcome="answered") or "done") == "done"


@pytest.mark.slow
def test_tag_sets_tags_on_the_current_trace(online):
    _, client = online
    activity = tracking.Activity("pytest-tags")
    activity.action("turn", lambda: activity.tag(intent="outing_guide", outcome="answered", mode="mock", verified=True))
    activity.tag(late="ignored")  # outside an action: no current trace, no error
    activity.close()
    tags = _trace(client, activity.events[-1]["trace_id"]).info.tags
    assert tags["intent"] == "outing_guide" and tags["outcome"] == "answered" and tags["mode"] == "mock"
    assert tags["verified"] == "True" and tags["operation"] == "turn"

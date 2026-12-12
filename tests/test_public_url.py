"""EVENT_FINDER_MLFLOW_PUBLIC_URL: browser links use the public MLflow address, tracing keeps MLFLOW_TRACKING_URI.

Under docker compose the app traces to http://mlflow:5000 (only resolvable inside the compose network), while the
browser must open http://localhost:5058.
"""
import os
import tempfile
from pathlib import Path

import pytest

UI_TMP = Path(tempfile.mkdtemp(prefix="event-finder-public-url-test-"))
os.environ.setdefault("EVENT_FINDER_DB", str(UI_TMP / "ui.db"))  # read by ui.common at import

from streamlit.testing.v1 import AppTest  # noqa: E402

from event_finder import tracking  # noqa: E402
from ui import common  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
INTERNAL = "http://mlflow:5000"
PUBLIC = "http://localhost:5058"


@pytest.mark.parametrize("public, tracking_uri, expected", [
    (PUBLIC, INTERNAL, PUBLIC),                         # public wins over an http tracking URI
    (PUBLIC + "/", "", PUBLIC),                         # ... even with tracing off; trailing slash dropped
    ("", INTERNAL, INTERNAL),                           # no public URL -> http tracking URI
    ("", "https://mlflow.example.com/", "https://mlflow.example.com"),
    ("", "sqlite:///mlflow.db", None),                  # not a web server -> no links
    ("", "", None),                                     # offline
    ("   ", "file:///tmp/mlruns", None),
    (PUBLIC, "sqlite:///mlflow.db", PUBLIC),            # local sqlite traces + a separate `mlflow ui`
])
def test_mlflow_ui_url_precedence(monkeypatch, public, tracking_uri, expected):
    monkeypatch.setenv("EVENT_FINDER_MLFLOW_PUBLIC_URL", public)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", tracking_uri)
    assert common.mlflow_ui_url() == expected
    assert tracking.uri() == tracking_uri.strip()       # tracing is unaffected by the public URL


def fake_activity():
    """An Activity that looks as if its MLflow run already started (no server is contacted by the page)."""
    act = tracking.Activity("streamlit")
    act.experiment_id, act.run_id, act.step = "7", "run123", 1
    act.events.append({"step": 1, "operation": "save_favorite", "status": "ok", "latency_ms": 3.2,
                       "trace_id": "tr-abc"})
    return act


def test_observability_links_use_public_url(monkeypatch):
    monkeypatch.setenv("MLFLOW_TRACKING_URI", INTERNAL)
    monkeypatch.setenv("EVENT_FINDER_MLFLOW_PUBLIC_URL", PUBLIC)
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30)
    at.session_state["actor"] = "alex"
    at.session_state["activity"] = fake_activity()
    at.run()
    at.switch_page("ui/pages/observability.py").run()
    assert not at.exception, [e.value for e in at.exception]

    sidebar = " ".join(m.value for m in at.sidebar.markdown)
    assert f"]({PUBLIC})" in sidebar and f"({INTERNAL})" not in sidebar

    text = " ".join(m.value for m in at.markdown)
    assert f"]({PUBLIC}/#/experiments/7/traces)" in text
    assert f"]({PUBLIC}/#/experiments/7/runs/run123)" in text
    assert f"`{INTERNAL}`" in text                      # where traces go is still shown, as text
    assert f"({INTERNAL}/" not in text                  # but never as a link

    table = at.dataframe[0].value
    assert list(table["trace"]) == [f"{PUBLIC}/#/experiments/7/traces?selectedEvaluationId=tr-abc"]


def test_observability_without_public_url_links_tracking_uri(monkeypatch):
    monkeypatch.delenv("EVENT_FINDER_MLFLOW_PUBLIC_URL", raising=False)
    monkeypatch.setenv("MLFLOW_TRACKING_URI", "http://127.0.0.1:5056")
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30)
    at.session_state["actor"] = "alex"
    at.session_state["activity"] = fake_activity()
    at.run()
    at.switch_page("ui/pages/observability.py").run()
    assert not at.exception, [e.value for e in at.exception]
    assert "](http://127.0.0.1:5056/#/experiments/7/runs/run123)" in " ".join(m.value for m in at.markdown)

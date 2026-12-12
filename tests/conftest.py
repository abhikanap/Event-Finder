"""Offline test setup. Runs before any test module imports event_finder: tracking.py reads its env at import."""
import os
import sys
import tempfile
from pathlib import Path

RUNS_DIR = Path(tempfile.mkdtemp(prefix="event-finder-test-runs-"))
os.environ["EVENT_FINDER_RUNS_DIR"] = str(RUNS_DIR)
os.environ.pop("MLFLOW_TRACKING_URI", None)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402

from scenarios.catalog import FIXED_NOW, make_store  # noqa: E402


PROJECT = Path(__file__).resolve().parents[1]
STRAY = ("mlflow.db", "mlruns")  # what MLflow leaves in the working directory when it falls back to its defaults


@pytest.fixture(scope="session", autouse=True)
def no_stray_mlflow_files_in_project():
    """Fail the run if any test leaves MLflow's default mlflow.db or mlruns/ in the project root."""
    before = {name for name in STRAY if (PROJECT / name).exists()}
    yield
    created = [name for name in STRAY if (PROJECT / name).exists() and name not in before]
    assert not created, f"tests created {created} in {PROJECT}: point MLflow at a tmp path"


@pytest.fixture
def now():
    return FIXED_NOW


@pytest.fixture
def store(tmp_path):
    """A Store on a fresh temp database with the fixed scenario clock (Wednesday 9 Dec 2026, 10:00 New York)."""
    return make_store(tmp_path / "test.db")


@pytest.fixture
def connected(store):
    store.connect("alex", "maya")
    store.connect("maya", "alex")
    return store

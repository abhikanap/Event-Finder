"""Correlated console/file logs and optional MLflow tracing.

One Activity = one MLflow RUN (experiment "event-finder" for the app, "event-finder-scenarios" for the suite).
Each Activity.action() = one TRACE in that experiment, linked to the run (trace metadata mlflow.sourceRun);
spans opened with Activity.span() inside the action (RETRIEVER / LLM / TOOL / CHAIN) nest under its root span.
Every trace carries the tags activity_id, step and operation, the same values written to the log line, so a
log line and its trace can be matched both ways. feedback() attaches an assessment to the latest trace.

Environment (read when used, not at import, except EVENT_FINDER_RUNS_DIR):
    MLFLOW_TRACKING_URI        empty = offline (no MLflow calls at all); e.g. http://127.0.0.1:5000 or sqlite:///mlflow.db
    EVENT_FINDER_RUNS_DIR      where logs/ and scenario results go (default: <project>/runs)
    EVENT_FINDER_LOG_LEVEL     level of the file log runs/logs/app.log (default INFO)
    EVENT_FINDER_LOG_CONSOLE   level of the stderr console log (default WARNING, so activity lines stay in the file
                               and do not clutter scenario progress; set INFO to see them on the console)
    MLFLOW_ENABLE_ASYNC_TRACE_LOGGING  defaults to "false" here: traces are exported synchronously as each action ends

Offline (MLFLOW_TRACKING_URI empty) nothing here imports or calls mlflow, so MLflow never falls back to its default
URI (sqlite:///mlflow.db in the working directory). With a sqlite:// URI, the experiments this module creates keep
their artifacts in an mlruns/ folder beside the database file, not in ./mlruns of whatever directory the process
was started from (MLflow's default for a sqlite backend without a server).

Traces are routed with start_span(trace_destination=MlflowExperimentLocation(id), run_id=...) per root span, never
via a global active experiment or run, so concurrent Streamlit script threads do not interfere.
"""
import json
import logging
import os
from collections import deque
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from logging.handlers import RotatingFileHandler
from pathlib import Path
from time import perf_counter
from uuid import uuid4

RUNS = Path(os.getenv("EVENT_FINDER_RUNS_DIR", Path(__file__).resolve().parents[1] / "runs"))
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
os.environ.setdefault("MLFLOW_HTTP_REQUEST_TIMEOUT", "3")
os.environ.setdefault("MLFLOW_HTTP_REQUEST_MAX_RETRIES", "0")
# Export each trace when its root span ends (one small request), so feedback can be attached at once. The async
# queue's flush waits up to 1 s per call for its consumer thread; set "true" to export in the background instead.
os.environ.setdefault("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")


def _level(variable, default):
    value = os.getenv(variable, default).strip().upper() or default
    return value if isinstance(logging.getLevelName(value), int) else default


def uri():
    """The MLflow tracking URI, read from the environment on every call ("" = offline)."""
    return os.getenv("MLFLOW_TRACKING_URI", "").strip()


@lru_cache(maxsize=1)
def logger():
    log = logging.getLogger("event-finder")
    if not log.handlers:
        path = RUNS / "logs" / "app.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        console = logging.StreamHandler()
        console.setLevel(_level("EVENT_FINDER_LOG_CONSOLE", "WARNING"))
        file = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        file.setLevel(_level("EVENT_FINDER_LOG_LEVEL", "INFO"))
        for handler in (console, file):
            handler.setFormatter(formatter)
            log.addHandler(handler)
        log.setLevel(min(console.level, file.level))
        log.propagate = False
    return log


@lru_cache(maxsize=4)
def _backend(tracking_uri):
    import mlflow

    mlflow.set_tracking_uri(tracking_uri)
    # Explicit trace destinations on root spans keep app and scenario traces separate.
    return mlflow, mlflow.MlflowClient(tracking_uri=tracking_uri)


def backend():
    """(mlflow, MlflowClient) for the current MLFLOW_TRACKING_URI, cached per URI; None when offline."""
    current = uri()
    if not current:
        return None
    mlflow, client = _backend(current)
    if mlflow.get_tracking_uri() != current:  # another URI was used since; the trace exporter follows the global one
        mlflow.set_tracking_uri(current)
    return mlflow, client


backend.cache_clear = _backend.cache_clear


def safe(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except Exception as exc:
        logger().warning("mlflow_unavailable operation=%s error_type=%s", function.__name__, type(exc).__name__)
        return None


def artifact_location(tracking_uri, name):
    """Where a new experiment keeps its artifacts: beside the database for sqlite URIs, else the server decides.

    Without this, MLflow gives experiments in a sqlite backend <current working directory>/mlruns/<id>, which
    leaves a stray mlruns/ wherever the app, tests or scenario suite happened to be started.
    """
    if not tracking_uri.startswith("sqlite:///"):
        return None  # http(s) servers have their own artifact root; file stores keep artifacts inside the store
    database = tracking_uri[len("sqlite:///"):].split("?", 1)[0]
    if not database or database == ":memory:":
        return None
    return (Path(database).expanduser().resolve().parent / "mlruns" / name).as_uri()


def experiment(name):
    _, client = backend()
    found = client.get_experiment_by_name(name)
    if found:
        return found.experiment_id
    try:
        return client.create_experiment(name, artifact_location=artifact_location(uri(), name))
    except Exception:
        found = client.get_experiment_by_name(name)
        if found:
            return found.experiment_id
        raise


class Activity:
    def __init__(self, label, suite=False):
        self.id = uuid4().hex
        self.label = label
        self.name = "event-finder-scenarios" if suite else "event-finder"
        self.suite = suite
        self.run_id = None
        self.experiment_id = None
        self.step = 0
        self.events = deque(maxlen=100)
        self.attempted = False
        self._pending = []  # feedback for a trace that is still open (an action nested inside another action)

    def _start(self):
        _, client = backend()
        self.experiment_id = experiment(self.name)
        run = client.create_run(self.experiment_id, run_name=f"{self.label}-{self.id[:8]}",
                                tags={"mode": "mock", "source": "scenario-suite" if self.suite else "streamlit"})
        self.run_id = run.info.run_id
        client.log_param(self.run_id, "assistant", "fixture-responder-v1")

    @contextmanager
    def span(self, name, kind="CHAIN", inputs=None, root=False):
        with ExitStack() as stack:
            span = None
            if self.run_id and backend():
                def open_span():
                    mlflow, _ = backend()
                    kwargs = {}
                    # An action inside another action (e.g. assistant.recommend within a scenario) is a child span
                    # of the enclosing trace, not a second trace.
                    if root and mlflow.get_current_active_span() is None:
                        from mlflow.entities.trace_location import MlflowExperimentLocation

                        kwargs = {"trace_destination": MlflowExperimentLocation(self.experiment_id),
                                  "run_id": self.run_id}
                    return stack.enter_context(mlflow.start_span(name=name, span_type=kind, **kwargs))
                span = safe(open_span)
                if span is not None and inputs is not None:
                    safe(span.set_inputs, inputs)
            yield span

    def output(self, span, data):
        if span is not None:
            safe(span.set_outputs, data)

    def action(self, name, function, inputs=None):
        if uri() and not self.attempted:
            self.attempted = True
            safe(self._start)
        self.step += 1
        step = self.step
        trace_id = None
        status = "ok"
        started = perf_counter()
        outermost = False
        if self.run_id and backend():
            outermost = safe(lambda: backend()[0].get_current_active_span() is None) or False
        try:
            with self.span(name, inputs=inputs, root=True) as span:
                trace_id = span.trace_id if span is not None else None
                if span is not None:
                    safe(span.set_attributes, {"event_finder.activity_id": self.id, "event_finder.step": step})
                if trace_id and outermost:
                    self._tag_trace(name, step)
                result = function()
                if isinstance(result, dict):
                    summary = {key: result[key] for key in ("outcome", "grounded", "passed") if key in result}
                    self.output(span, summary or {"status": "ok"})
                else:
                    self.output(span, {"status": "ok"})
                return result
        except Exception as exc:
            status = type(exc).__name__
            raise
        finally:
            latency = round((perf_counter() - started) * 1000, 2)
            event = {"step": step, "operation": name, "status": status, "latency_ms": latency, "trace_id": trace_id}
            self.events.append(event)
            logger().log(logging.INFO if status == "ok" else logging.WARNING,
                         "activity=%s run=%s %s", self.id, self.run_id or "-", json.dumps(event))
            if outermost and self._pending:
                pending, self._pending = self._pending, []
                for args in pending:
                    self._log_feedback(*args)
            if self.run_id and backend():
                _, client = backend()
                safe(client.log_metric, self.run_id, "latency_ms", latency, step=step)
                safe(client.log_metric, self.run_id, "succeeded", int(status == "ok"), step=step)

    def _tag_trace(self, operation, step):
        mlflow, _ = backend()
        tags = {"activity_id": self.id, "step": str(step), "operation": operation, "label": self.label,
                "source": "scenario-suite" if self.suite else "streamlit"}
        safe(mlflow.update_current_trace, tags=tags,
             metadata={"event_finder.activity_id": self.id, "event_finder.step": str(step)},
             session_id=self.id)

    def tag(self, **tags):
        """Set tags (values as strings) on the current trace. No-op offline or outside an action's trace."""
        if not (self.run_id and backend() and tags):
            return
        mlflow, _ = backend()
        if safe(mlflow.get_current_active_span) is None:
            return
        safe(mlflow.update_current_trace, tags={key: str(value) for key, value in tags.items()})

    def feedback(self, name, value, source="CODE"):
        trace_id = self.events[-1]["trace_id"] if self.events else None
        if not (trace_id and backend()):
            return
        active = safe(backend()[0].get_current_active_span)
        if active is not None and active.trace_id == trace_id:
            self._pending.append((trace_id, name, value, source))  # logged when the enclosing action ends
        else:
            self._log_feedback(trace_id, name, value, source)

    def _log_feedback(self, trace_id, name, value, source):
        if backend():
            from mlflow.entities import AssessmentSource

            mlflow, _ = backend()
            # Traces are exported asynchronously; the trace must exist before an assessment can be attached.
            safe(mlflow.flush_trace_async_logging)
            safe(mlflow.log_feedback, trace_id=trace_id, name=name, value=value,
                 source=AssessmentSource(source_type=source, source_id="event-finder"))

    def close(self, status="FINISHED"):
        if self.run_id and backend():
            mlflow, client = backend()
            safe(mlflow.flush_trace_async_logging)
            safe(client.set_terminated, self.run_id, status=status)

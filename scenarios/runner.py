"""Run the scripted scenario catalogue, check code expectations, record everything.

    python -m scenarios.runner                         # every scenario
    python -m scenarios.runner change-vote retried-send

Each scenario gets a fresh temp SQLite database and a fixed clock, and runs as ONE action of a shared
tracking.Activity(..., suite=True). With MLFLOW_TRACKING_URI set, that gives one MLflow run in the
"event-finder-scenarios" experiment for the suite and one trace per scenario (assistant spans nest inside it), each
with a "passed" feedback assessment; the suite run also gets pass_rate/passed/failed metrics and a per-scenario table.
Without MLFLOW_TRACKING_URI everything still runs offline and is logged to runs/logs/app.log.

Results: runs/scenarios/<suite_id>.json, and a copy of the latest at scenarios/published/latest.json.
Exit code 1 when any scenario fails.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from event_finder import tracking  # noqa: E402
from scenarios.catalog import BY_ID, SCENARIOS, Context, ScenarioSpec, make_store  # noqa: E402

PUBLISHED = Path(__file__).resolve().parent / "published"


def check(spec: ScenarioSpec, facts: dict) -> list[str]:
    """Compare observed facts with the spec's expectations. Returns failures (empty = passed)."""
    return [f"{key}: expected {want!r}, got {facts.get(key, '<missing>')!r}"
            for key, want in spec.expect.items() if facts.get(key, object()) != want]


def run_one(spec: ScenarioSpec, activity: tracking.Activity) -> dict:
    """Run one scenario inside its own temp directory, as one Activity action (one trace)."""
    started = perf_counter()
    ctx_notes: list = []

    def body():
        with tempfile.TemporaryDirectory(prefix=f"ef-{spec.id}-") as tmp:
            try:
                ctx = Context(make_store(Path(tmp) / "scenario.db", spec.now, spec.catalog_at), activity, ctx_notes)
                facts = spec.steps(ctx)
                failures, error = check(spec, facts), ""
            except Exception as exc:  # an unexpected error is a failed scenario, not a crashed suite
                facts, failures = {}, []
                error = f"{type(exc).__name__}: {exc}"
                ctx_notes.append(traceback.format_exc(limit=4))
        return {"outcome": "passed" if not failures and not error else "failed", "passed": not failures and not error,
                "facts": facts, "failures": failures, "error": error}

    result = activity.action(f"scenario:{spec.id}", body,
                             {"scenario": spec.id, "category": spec.category, "phase": spec.phase, "actors": spec.actors})
    activity.feedback("passed", result["passed"])
    trace_id = activity.events[-1]["trace_id"] if activity.events else None
    return {"id": spec.id, "title": spec.title, "category": spec.category, "phase": spec.phase, "actors": spec.actors,
            "criteria": spec.criteria, "expect": spec.expect, "passed": result["passed"], "facts": result["facts"],
            "expectation_failures": result["failures"], "error": result["error"], "notes": ctx_notes,
            "ms": round((perf_counter() - started) * 1000, 1), "trace_id": trace_id}


def run_suite(ids: list[str] | None = None, on_done=None, publish: bool = True) -> dict:
    unknown = [i for i in ids or [] if i not in BY_ID]
    if unknown:
        raise SystemExit(f"Unknown scenario id(s): {', '.join(unknown)}. Known: {', '.join(BY_ID)}")
    specs = [BY_ID[i] for i in ids] if ids else SCENARIOS
    suite_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    activity = tracking.Activity(f"scenarios-{suite_id}", suite=True)
    started = perf_counter()
    rows = []
    for index, spec in enumerate(specs, 1):
        row = run_one(spec, activity)
        rows.append(row)
        if on_done:
            on_done(index, len(specs), row)
    passed = sum(row["passed"] for row in rows)
    summary = {"suite_id": suite_id, "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "mode": "mock", "n": len(rows), "passed": passed, "failed": len(rows) - passed,
               "pass_rate": passed / max(1, len(rows)), "seconds": round(perf_counter() - started, 2),
               "mlflow_run_id": activity.run_id, "rows": rows}
    out = tracking.RUNS / "scenarios" / f"{suite_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, default=str))
    summary["file"] = str(out)
    if publish:
        PUBLISHED.mkdir(exist_ok=True)
        shutil.copyfile(out, PUBLISHED / "latest.json")
    _log_suite(activity, summary)
    activity.close("FINISHED" if summary["failed"] == 0 else "FAILED")
    return summary


def _log_suite(activity: tracking.Activity, s: dict) -> None:
    if not activity.run_id:
        return
    _, client = tracking.backend()
    run = activity.run_id
    for key in ("pass_rate", "passed", "failed"):
        tracking.safe(client.log_metric, run, key, s[key])
    tracking.safe(client.log_metric, run, "suite_seconds", s["seconds"])
    for row in s["rows"]:
        tracking.safe(client.log_metric, run, f"scenario.{row['id']}.passed", float(row["passed"]))
    table = {key: [] for key in ("id", "title", "category", "phase", "passed", "ms", "failures", "trace_id")}
    for row in s["rows"]:
        for key in ("id", "title", "category", "phase", "passed", "ms", "trace_id"):
            table[key].append(row[key])
        table["failures"].append("; ".join(row["expectation_failures"] + ([row["error"]] if row["error"] else [])))
    tracking.safe(client.log_table, run, table, "scenario_results.json")
    tracking.safe(client.log_dict, run, s, "suite.json")
    tracking.safe(client.set_tag, run, "suite_id", s["suite_id"])


def main(argv: list[str]) -> int:
    def done(index, total, row):
        mark = "PASS" if row["passed"] else "FAIL"
        print(f"[{index}/{total}] {mark} {row['id']} ({row['ms']:.0f} ms)", flush=True)
        for failure in row["expectation_failures"] + ([row["error"]] if row["error"] else []):
            print(f"        x {failure[:200]}", flush=True)

    s = run_suite(argv or None, on_done=done)
    print(f"\n{s['passed']}/{s['n']} passed ({s['pass_rate']:.0%}) in {s['seconds']:.2f}s - {s['file']}"
          + (f" - MLflow run {s['mlflow_run_id']}" if s.get("mlflow_run_id") else ""), flush=True)
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

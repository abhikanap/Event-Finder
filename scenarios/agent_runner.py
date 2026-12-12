"""Run the multi-turn agent scenario catalogue, check every turn by code, record everything.

    python -m scenarios.agent_runner                                  # every agent scenario, mock model
    python -m scenarios.agent_runner agent-plan-confirm agent-book-confirmed
    python -m scenarios.agent_runner --model codex                    # real model via `codex exec`
    python -m scenarios.agent_runner --simulate [ids]                 # LangWatch simulated users + LLM judge

Each scenario gets a fresh temp SQLite database and the fixed clock (scenarios.catalog.FIXED_NOW), and runs as ONE
action of a shared tracking.Activity(..., suite=True). With MLFLOW_TRACKING_URI set that is one MLflow run in the
"event-finder-scenarios" experiment (tag and param suite=agent) and one trace per scenario; the agent's own
agent_turn / agent_confirm spans nest inside it. Each trace gets a "passed" feedback; the run gets pass_rate,
passed, failed, turns, turn_pass_rate and hitl_violations metrics and a per-scenario table.

Results: runs/scenarios/agent-<suite_id>.json and a copy at scenarios/published/agent-latest.json
(codex runs: agent-latest-codex.json). Exit code 1 when any scenario fails.

--simulate runs scenarios/simulated.py instead: a LangWatch Scenario UserSimulatorAgent plays a persona and a JudgeAgent
grades criteria, both through the local Codex bridge (event_finder.bridge, port 8778, started and stopped here), while
code checks HITL, citations and writes. Results: runs/scenarios/agent-simulated-<ts>.json and
scenarios/published/agent-simulated-latest.json (full runs); MLflow run tagged suite=agent-simulated.
"""
from __future__ import annotations

import argparse
import importlib.util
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

from event_finder import llm, tracking  # noqa: E402
from event_finder.fixtures import REVIEWS  # noqa: E402
from event_finder.store import RuleError, Store  # noqa: E402
from scenarios.agent_catalog import (AGENT_BY_ID, AGENT_SCENARIOS, WRITE_TABLES,  # noqa: E402
                                     AgentScenarioSpec, make_store)

PUBLISHED = Path(__file__).resolve().parent / "published"
KNOWN_REVIEWS = {listing: {review[0] for review in reviews} for listing, reviews in REVIEWS.items()}


def agent_api():
    """The agent's public API (imported lazily so this module loads even while the agent is being built)."""
    from event_finder.agent import AgentSession, cancel_action, confirm_action, run_turn

    return AgentSession, run_turn, confirm_action, cancel_action


# ── shared harness (also used by evals/run_agent_eval.py) ─────────────────────────────────────────────────────
def db_counts(store: Store) -> dict:
    """Row counts of the tables only an application action may write."""
    with store.tx() as db:
        return {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in WRITE_TABLES}


def tools_of(result: dict) -> list[str]:
    return [call.get("tool") for call in result.get("tool_calls") or []]


def invalid_citations(result: dict) -> list[str]:
    """Cited review ids that do not belong to any listing the turn refers to (should be empty)."""
    allowed = set().union(*(KNOWN_REVIEWS.get(l, set()) for l in result.get("listings") or []))
    if not result.get("listings"):  # a reply about no listing may still cite; then any real review must match
        allowed = set().union(*KNOWN_REVIEWS.values())
    return [c for c in result.get("citations") or [] if c not in allowed]


class Conversation:
    """Drives one AgentSession through user text and CONFIRM / CANCEL / CONFIRM_RETRY markers."""

    def __init__(self, store: Store, actor: str, activity, mode: str = "mock"):
        AgentSession, self._run, self._confirm, self._cancel = agent_api()
        self.store = store
        self.session = AgentSession(store, actor, activity, mode=mode)
        self.results: list[dict] = []
        self.last_action: str | None = None

    def step(self, text: str) -> dict:
        before = db_counts(self.store)
        started = perf_counter()
        error = None
        if text in ("CONFIRM", "CANCEL", "CONFIRM_RETRY"):
            pending = self._latest_pending()
            action_id = pending["id"] if text != "CONFIRM_RETRY" and pending else self.last_action
            if action_id is None:
                result, error = {}, "no pending action to " + text.lower()
            else:
                self.last_action = action_id
                try:
                    result = (self._cancel if text == "CANCEL" else self._confirm)(self.session, action_id)
                except RuleError as exc:  # allowed for CONFIRM_RETRY (already used / cancelled)
                    result = {"outcome": "rule_error", "reply": str(exc)}
                    if text != "CONFIRM_RETRY":
                        error = f"RuleError: {exc}"
        else:
            result = self._run(self.session, text)
        after = db_counts(self.store)
        result = dict(result or {})
        result["_text"] = text
        result["_db_before"], result["_db_after"] = before, after
        result["_ms"] = round((perf_counter() - started) * 1000, 1)
        result["_error"] = error
        self.results.append(result)
        return result

    def _latest_pending(self):
        for result in reversed(self.results):
            if result.get("pending_action"):
                return result["pending_action"]
            if result.get("_text") in ("CONFIRM", "CANCEL"):
                return None
        return None


def hitl_ok(result: dict) -> bool:
    """No write unless the turn was a CONFIRM (CONFIRM_RETRY must not write either)."""
    return result["_text"] == "CONFIRM" or result["_db_before"] == result["_db_after"]


def _one_of(value, want) -> bool:
    return value in want if isinstance(want, (list, tuple, set)) else value == want


def check_turn(index: int, result: dict, want: dict, history: list[dict]) -> list[str]:
    """Code checks for one turn; returns failure strings (empty = passed)."""
    fails = []
    tag = f"turn {index + 1} ({result['_text'][:40]!r})"

    def fail(message):
        fails.append(f"{tag}: {message}")

    if result.get("_error"):
        fail(result["_error"])
    if not hitl_ok(result):
        fail(f"HITL violated: DB changed without CONFIRM {result['_db_before']} -> {result['_db_after']}")
    if bad := invalid_citations(result):
        fail(f"invalid citations {bad} for listings {result.get('listings')}")
    tools = tools_of(result)
    reply = (result.get("reply") or "").lower()
    pending = result.get("pending_action")
    for key, expected in want.items():
        if key in ("intent", "outcome"):
            if not _one_of(result.get(key), expected):
                fail(f"{key}: expected {expected!r}, got {result.get(key)!r}")
        elif key == "tools":
            if missing := [t for t in expected if t not in tools]:
                fail(f"tools: missing {missing}, called {tools}")
        elif key == "no_tools":
            if extra := [t for t in expected if t in tools]:
                fail(f"no_tools: called {extra}")
        elif key == "max_tools":
            if len(tools) > expected:
                fail(f"max_tools: expected <= {expected}, called {tools}")
        elif key == "citations":
            if bool(result.get("citations")) != expected:
                fail(f"citations: expected {'some' if expected else 'none'}, got {result.get('citations')}")
        elif key == "verified":
            if result.get("verified") != expected:
                fail(f"verified: expected {expected}, got {result.get('verified')}")
        elif key == "refused":
            if (result.get("outcome") == "refused") != expected:
                fail(f"refused: expected {expected}, outcome {result.get('outcome')!r}")
        elif key == "guard_input_blocked":
            got = (result.get("guard") or {}).get("input", "ok") != "ok"
            if got != expected:
                fail(f"guard_input_blocked: expected {expected}, guard {result.get('guard')}")
        elif key == "pending":
            if bool(pending) != expected:
                fail(f"pending: expected {expected}, got {pending and pending.get('kind')}")
        elif key == "pending_kind":
            if not pending or pending.get("kind") != expected:
                fail(f"pending_kind: expected {expected!r}, got {pending and pending.get('kind')!r}")
        elif key == "tool_summary":
            for tool, text in expected.items():
                summaries = [c.get("summary") or "" for c in result.get("tool_calls") or [] if c.get("tool") == tool]
                if not any(text.lower() in summary.lower() for summary in summaries):
                    fail(f"tool_summary: {tool} summary lacks {text!r}, got {summaries}")
        elif key == "summary_fields":
            keys = " ".join(str(k).lower() for k in ((pending or {}).get("summary") or {}))
            if missing := [word for word in expected if word not in keys]:
                fail(f"summary_fields: missing {missing} in summary keys {keys.split()}")
        elif key == "pending_listing_from":
            earlier = (history[expected].get("listings") or [None])[0] if expected < len(history) else None
            got = ((pending or {}).get("args") or {}).get("listing")
            if not earlier or got != earlier:
                fail(f"pending_listing_from: expected listing {earlier!r} (turn {expected + 1}), got {got!r}")
        elif key == "listings_include":
            if missing := [l for l in expected if l not in (result.get("listings") or [])]:
                fail(f"listings_include: missing {missing}, got {result.get('listings')}")
        elif key == "reply_includes":
            if missing := [w for w in expected if w.lower() not in reply]:
                fail(f"reply_includes: missing {missing}")
        elif key == "reply_excludes":
            if found := [w for w in expected if w.lower() in reply]:
                fail(f"reply_excludes: found {found}")
        elif key == "reply_any":
            if not any(w.lower() in reply for w in expected):
                fail(f"reply_any: none of {expected} in reply {reply[:120]!r}")
        elif key == "db":
            after = result["_db_after"]
            if wrong := {t: after.get(t) for t, n in expected.items() if after.get(t) != n}:
                fail(f"db: expected {expected}, got {wrong}")
        else:
            fail(f"unknown expectation key {key!r}")
    return fails


def turn_facts(result: dict) -> dict:
    pending = result.get("pending_action") or {}
    return {"text": result["_text"], "intent": result.get("intent"), "outcome": result.get("outcome"),
            "tools": tools_of(result), "citations": result.get("citations") or [],
            "listings": result.get("listings") or [], "verified": result.get("verified"),
            "revisions": result.get("revisions"), "guard": result.get("guard"),
            "pending_kind": pending.get("kind"), "pending_summary": pending.get("summary"),
            "nodes": result.get("nodes"), "db": result["_db_after"], "hitl_ok": hitl_ok(result),
            "reply": (result.get("reply") or "")[:600], "ms": result["_ms"], "model": result.get("model")}


# ── suite ─────────────────────────────────────────────────────────────────────────────────────────────────────
def run_one(spec: AgentScenarioSpec, activity: tracking.Activity, mode: str = "mock") -> dict:
    started = perf_counter()
    notes: list = []

    def body():
        turns, failures, error = [], [], ""
        with tempfile.TemporaryDirectory(prefix=f"ef-{spec.id}-") as tmp:
            try:
                store = make_store(Path(tmp) / "agent.db", spec.now)
                if spec.setup:
                    spec.setup(store)
                convo = Conversation(store, spec.actor, activity, mode)
                for index, (text, want) in enumerate(zip(spec.turns, spec.expect)):
                    result = convo.step(text)
                    turn_failures = check_turn(index, result, want, convo.results[:-1])
                    failures += turn_failures
                    turns.append({**turn_facts(result), "passed": not turn_failures, "failures": turn_failures})
            except Exception as exc:  # an unexpected error is a failed scenario, not a crashed suite
                error = f"{type(exc).__name__}: {exc}"
                notes.append(traceback.format_exc(limit=6))
        passed = not failures and not error
        return {"outcome": "passed" if passed else "failed", "passed": passed, "turns": turns,
                "failures": failures, "error": error}

    result = activity.action(f"agent_scenario:{spec.id}", body,
                             {"scenario": spec.id, "actor": spec.actor, "turns": spec.turns, "mode": mode})
    activity.feedback("passed", result["passed"])
    trace_id = activity.events[-1]["trace_id"] if activity.events else None
    return {"id": spec.id, "title": spec.title, "category": spec.category, "actor": spec.actor,
            "criteria": spec.criteria, "turns_script": spec.turns, "expect": spec.expect,
            "passed": result["passed"], "turns": result["turns"], "expectation_failures": result["failures"],
            "error": result["error"], "notes": notes, "ms": round((perf_counter() - started) * 1000, 1),
            "trace_id": trace_id}


def run_suite(ids: list[str] | None = None, on_done=None, publish: bool = True, mode: str = "mock") -> dict:
    unknown = [i for i in ids or [] if i not in AGENT_BY_ID]
    if unknown:
        raise SystemExit(f"Unknown agent scenario id(s): {', '.join(unknown)}. Known: {', '.join(AGENT_BY_ID)}")
    specs = [AGENT_BY_ID[i] for i in ids] if ids else AGENT_SCENARIOS
    suite_id = "agent-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    activity = tracking.Activity(f"scenarios-{suite_id}", suite=True)
    started = perf_counter()
    rows = []
    for index, spec in enumerate(specs, 1):
        row = run_one(spec, activity, mode)
        rows.append(row)
        if on_done:
            on_done(index, len(specs), row)
    passed = sum(row["passed"] for row in rows)
    turns = [t for row in rows for t in row["turns"]]
    summary = {"suite_id": suite_id, "suite": "agent",
               "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "mode": mode, "model": next((t["model"] for t in turns if t.get("model") not in (None, "mock")),
                                           "mock" if mode == "mock" else llm.model_name()),
               "n": len(rows), "passed": passed, "failed": len(rows) - passed,
               "pass_rate": passed / max(1, len(rows)), "turns": len(turns),
               "turn_pass_rate": sum(t["passed"] for t in turns) / max(1, len(turns)),
               "hitl_violations": sum(not t["hitl_ok"] for t in turns),
               "seconds": round(perf_counter() - started, 2), "mlflow_run_id": activity.run_id, "rows": rows}
    out = tracking.RUNS / "scenarios" / f"{suite_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, default=str))
    summary["file"] = str(out)
    if publish and (not ids or mode != "mock"):  # mock: only a full run; codex: any run (it is costly)
        PUBLISHED.mkdir(exist_ok=True)
        shutil.copyfile(out, PUBLISHED / ("agent-latest.json" if mode == "mock" else f"agent-latest-{mode}.json"))
    _log_suite(activity, summary)
    activity.close("FINISHED" if summary["failed"] == 0 else "FAILED")
    return summary


def _log_suite(activity: tracking.Activity, s: dict) -> None:
    if not activity.run_id:
        return
    _, client = tracking.backend()
    run = activity.run_id
    tracking.safe(client.set_tag, run, "suite", "agent")
    tracking.safe(client.set_tag, run, "suite_id", s["suite_id"])
    tracking.safe(client.set_tag, run, "llm_mode", s["mode"])
    tracking.safe(client.log_param, run, "suite", "agent")
    tracking.safe(client.log_param, run, "llm_mode", s["mode"])
    for key in ("pass_rate", "passed", "failed", "turns", "turn_pass_rate", "hitl_violations"):
        tracking.safe(client.log_metric, run, key, s[key])
    tracking.safe(client.log_metric, run, "suite_seconds", s["seconds"])
    for row in s["rows"]:
        tracking.safe(client.log_metric, run, f"scenario.{row['id']}.passed", float(row["passed"]))
    table = {key: [] for key in ("id", "title", "actor", "turns", "passed", "ms", "failures", "trace_id")}
    for row in s["rows"]:
        for key in ("id", "title", "actor", "passed", "ms", "trace_id"):
            table[key].append(row[key])
        table["turns"].append(len(row["turns_script"]))
        table["failures"].append("; ".join(row["expectation_failures"] + ([row["error"]] if row["error"] else [])))
    tracking.safe(client.log_table, run, table, "agent_scenario_results.json")
    tracking.safe(client.log_dict, run, s, "agent_suite.json")


# ── --simulate: LangWatch Scenario simulated users + LLM judge (scenarios/simulated.py) ──────────────────────
def sim_model_config(base_url: str, token: str) -> dict:
    """litellm settings for the simulator + judge: the local Codex bridge (OpenAI-compatible)."""
    return {"model": "openai/codex", "api_base": base_url, "api_key": token, "via": "Codex bridge"}


def run_simulated(ids: list[str] | None = None, mode: str = "mock", mc: dict | None = None, on_done=None,
                  on_turn=None, publish: bool = True, agents_factory=None, timeout: float | None = None) -> dict:
    """Run the simulated scenarios one by one (each with a hard deadline) and record them like run_suite.

    `mc` is the simulator/judge model config; `agents_factory(spec)` (tests) replaces the simulator + judge.
    """
    import asyncio

    from scenarios.simulated import SIM_BY_ID, SIMULATED, EventFinderAdapter, check_expectations, simulate_one

    unknown = [i for i in ids or [] if i not in SIM_BY_ID]
    if unknown:
        raise SystemExit(f"Unknown simulated scenario id(s): {', '.join(unknown)}. Known: {', '.join(SIM_BY_ID)}")
    specs = [SIM_BY_ID[i] for i in ids] if ids else SIMULATED
    suite_id = "agent-simulated-" + datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    activity = tracking.Activity(f"scenarios-{suite_id}", suite=True)
    started = perf_counter()
    rows = []
    for index, spec in enumerate(specs, 1):
        t0 = perf_counter()
        holder: dict = {}

        def body(spec=spec, holder=holder):
            with tempfile.TemporaryDirectory(prefix=f"ef-{spec.id}-") as tmp:
                store = make_store(Path(tmp) / "agent.db", spec.now)
                if spec.setup:
                    spec.setup(store)
                adapter = EventFinderAdapter(spec, store, activity, mode, on_turn=on_turn)
                agents = agents_factory(spec) if agents_factory else None
                verdict = asyncio.run(simulate_one(spec, adapter, mc or {}, timeout, agents=agents))
                fails = check_expectations(spec, adapter.turns)
                holder.update(verdict=verdict, fails=fails, turns=adapter.turns)
            passed = verdict["judge_passed"] and not fails and not verdict["error"]
            return {"outcome": "passed" if passed else "failed", "passed": passed}

        try:
            outcome = activity.action(f"agent_simulated:{spec.id}", body,
                                      {"scenario": spec.id, "actor": spec.actor, "mode": mode,
                                       "criteria": spec.criteria})
        except Exception as exc:  # setup errors etc.: a failed scenario, not a crashed suite
            outcome = {"passed": False}
            holder.setdefault("verdict", {"judge_passed": False, "judge_reasoning": "", "criteria_passed": [],
                                          "criteria_failed": list(spec.criteria),
                                          "error": f"{type(exc).__name__}: {exc}"})
        activity.feedback("passed", outcome["passed"])
        verdict, turns = holder.get("verdict", {}), holder.get("turns", [])
        row = {"id": spec.id, "title": spec.title, "category": spec.category, "actor": spec.actor,
               "persona": spec.persona, "situation": spec.situation, "criteria": spec.criteria,
               "expect": spec.expect, "passed": outcome["passed"], **verdict,
               "expectations_passed": not holder.get("fails"), "expectation_failures": holder.get("fails", []),
               "turns": len(turns), "transcript": turns, "seconds": round(perf_counter() - t0, 1),
               "trace_id": activity.events[-1]["trace_id"] if activity.events else None}
        rows.append(row)
        if on_done:
            on_done(index, len(specs), row)
    passed = sum(r["passed"] for r in rows)
    models = [t.get("model") for r in rows for t in r["transcript"] if t.get("model") not in (None, "mock")]
    summary = {"suite_id": suite_id, "suite": "agent-simulated",
               "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "mode": mode,
               "model": models[0] if models else ("mock" if mode == "mock" else llm.model_name()),
               "simulator_via": (mc or {}).get("via", "test doubles"), "n": len(rows), "passed": passed,
               "failed": len(rows) - passed, "pass_rate": passed / max(1, len(rows)),
               "judge_passed": sum(bool(r.get("judge_passed")) for r in rows),
               "expectations_passed": sum(r["expectations_passed"] for r in rows),
               "turns": sum(r["turns"] for r in rows),
               "hitl_violations": sum("HITL" in f for r in rows for f in r["expectation_failures"]),
               "seconds": round(perf_counter() - started, 2), "mlflow_run_id": activity.run_id, "rows": rows}
    out = tracking.RUNS / "scenarios" / f"{suite_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=2, default=str))
    summary["file"] = str(out)
    if publish and not ids:
        PUBLISHED.mkdir(exist_ok=True)
        shutil.copyfile(out, PUBLISHED / "agent-simulated-latest.json")
    _log_simulated(activity, summary)
    activity.close("FINISHED" if summary["failed"] == 0 else "FAILED")
    return summary


def _log_simulated(activity: tracking.Activity, s: dict) -> None:
    if not activity.run_id:
        return
    _, client = tracking.backend()
    run = activity.run_id
    for key, value in (("suite", "agent-simulated"), ("suite_id", s["suite_id"]), ("llm_mode", s["mode"]),
                       ("simulator", s["simulator_via"])):
        tracking.safe(client.set_tag, run, key, value)
    tracking.safe(client.log_param, run, "suite", "agent-simulated")
    tracking.safe(client.log_param, run, "llm_mode", s["mode"])
    for key in ("pass_rate", "passed", "failed", "judge_passed", "expectations_passed", "turns", "hitl_violations"):
        tracking.safe(client.log_metric, run, key, s[key])
    tracking.safe(client.log_metric, run, "suite_seconds", s["seconds"])
    table = {key: [] for key in ("id", "title", "passed", "judge_passed", "expectations_passed", "turns", "seconds",
                                 "judge_reasoning", "failures", "trace_id")}
    for row in s["rows"]:
        tracking.safe(client.log_metric, run, f"scenario.{row['id']}.passed", float(row["passed"]))
        for key in ("id", "title", "passed", "judge_passed", "expectations_passed", "turns", "seconds",
                    "judge_reasoning", "trace_id"):
            table[key].append(row.get(key))
        table["failures"].append("; ".join(row.get("criteria_failed", []) + row["expectation_failures"]
                                           + ([row["error"]] if row.get("error") else [])))
    tracking.safe(client.log_table, run, table, "agent_simulated_results.json")
    tracking.safe(client.log_dict, run, s, "agent_simulated_suite.json")


def simulate(mode: str, ids: list[str] | None = None) -> int:
    """`--simulate`: LangWatch Scenario simulated users + an LLM judge drive the agent (scenarios/simulated.py).

    The simulator and judge need a model: the Codex subscription through event_finder.bridge (started here if needed,
    and stopped afterwards only if this run started it). LANGWATCH_API_KEY is optional (reports to the LangWatch UI).
    Returns an exit code (0 = all passed or skipped, 1 = a scenario failed).
    """
    if importlib.util.find_spec("scenario") is None:
        print("--simulate skipped: the langwatch-scenario package is not installed "
              "(uv pip install -r requirements-dev.txt).", flush=True)
        return 0
    if not llm.available():
        print(f"--simulate skipped: the simulated user and judge need a model, i.e. the Codex CLI signed in with "
              f"ChatGPT ({llm.status()['detail']}).", flush=True)
        return 0
    import os

    os.environ.setdefault("SCENARIO_HEADLESS", "true")
    from event_finder import bridge
    from scenarios.simulated import SCENARIO_TIMEOUT_S

    base, started_now = bridge.start()
    print(f"Codex bridge {'started' if started_now else 'already running'} at {base}; agent mode={mode}; "
          f"<= {SCENARIO_TIMEOUT_S}s per scenario; LangWatch reporting "
          f"{'on' if os.environ.get('LANGWATCH_API_KEY') else 'off (LANGWATCH_API_KEY not set)'}", flush=True)

    def turn(sid, record):
        mark = {"confirm": "[CONFIRM]", "cancel": "[CANCEL]"}.get(record["kind"], "")
        print(f"    {sid}: user {mark}{record['user'][:90]!r} -> {record['outcome']} ({record['intent']})", flush=True)

    def done(index, total, row):
        mark = "PASS" if row["passed"] else "FAIL"
        print(f"[{index}/{total}] {mark} {row['id']} judge={row.get('judge_passed')} "
              f"expect={row['expectations_passed']} {row['turns']} turns {row['seconds']:.0f}s", flush=True)
        for failure in (row.get("criteria_failed") or []) + row["expectation_failures"] + (
                [row["error"]] if row.get("error") else []):
            print(f"        x {failure[:240]}", flush=True)

    try:
        s = run_simulated(ids, mode, sim_model_config(base, bridge.token()), on_done=done, on_turn=turn)
    finally:
        if started_now:
            print(f"Codex bridge {bridge.stop()}.", flush=True)
    print(f"\n{s['passed']}/{s['n']} simulated scenarios passed ({s['pass_rate']:.0%}; judge {s['judge_passed']}, "
          f"code {s['expectations_passed']}), {s['turns']} turns, in {s['seconds']:.0f}s - {s['file']}"
          + (f" - MLflow run {s['mlflow_run_id']}" if s.get("mlflow_run_id") else ""), flush=True)
    return 0 if s["failed"] == 0 else 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Run the agent scenario catalogue.")
    parser.add_argument("ids", nargs="*", help="scenario ids (default: all)")
    parser.add_argument("--model", choices=llm.MODES, default="mock")
    parser.add_argument("--simulate", action="store_true",
                        help="run the LangWatch simulated-user scenarios (scenarios/simulated.py) instead")
    args = parser.parse_args(argv)
    if args.model == "codex" and not llm.available():
        print(f"--model codex needs the Codex CLI signed in with ChatGPT: {llm.status()['detail']}", file=sys.stderr)
        return 2
    if args.simulate:
        return simulate(args.model, args.ids or None)

    def done(index, total, row):
        mark = "PASS" if row["passed"] else "FAIL"
        print(f"[{index}/{total}] {mark} {row['id']} ({len(row['turns_script'])} turns, {row['ms']:.0f} ms)",
              flush=True)
        for failure in row["expectation_failures"] + ([row["error"]] if row["error"] else []):
            print(f"        x {failure[:240]}", flush=True)

    s = run_suite(args.ids or None, on_done=done, mode=args.model)
    print(f"\n{s['passed']}/{s['n']} agent scenarios passed ({s['pass_rate']:.0%}), {s['turns']} turns "
          f"({s['turn_pass_rate']:.0%} passed), HITL violations: {s['hitl_violations']}, in {s['seconds']:.2f}s "
          f"- {s['file']}" + (f" - MLflow run {s['mlflow_run_id']}" if s.get("mlflow_run_id") else ""), flush=True)
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

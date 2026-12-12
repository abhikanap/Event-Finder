"""The LangGraph turn workflow and the public API: run_turn, confirm_action, cancel_action (docs/agent-design.md).

    input_guard ─► router ─► planner ─► tools ─► responder ─► verifier ─► output_guard ─► confirm_gate ─► finalize
         │           │                              │          │  ▲  │          │                            ▲
         │           │                              │          ▼  │  │          └──── no pending action ─────┤
         │           │                              │        reviser │ (failed twice)                        │
         │           │                              └─(model error)─►fallback ─► output_guard                │
         └─blocked───┴─ clarify / out_of_scope ──────────────────────────────────────────────────────────────┘

State persists per conversation with MemorySaver (thread_id = session.id): `memory` (last listings, focus listing,
last meetup, last person) and `history`. Everything else in TurnState is reset by run_turn each turn.

Failure injection: run_turn(session, text, failure="Timeout" | "Unsupported citation" | "Invalid JSON") or
AgentSession(..., failure=...) simulates a model failure without a model call (see nodes.py); the result carries
"failure_injected" and the trace a failure_injected tag.
"""
from __future__ import annotations

import copy
import time
from functools import lru_cache

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from .. import llm
from ..store import RuleError
from . import nodes as N
from .state import PER_TURN_DEFAULTS, AgentSession, TurnState, check_failure, empty_memory

RESULT_KEYS = ("turn", "reply", "intent", "slots", "outcome", "tool_calls", "citations", "listings", "verified",
               "revisions", "guard", "pending_action", "mode", "model", "trace_id", "nodes", "failure_injected")
_SESSION_DEFAULT = object()


def build_graph(checkpointer=None):
    """Compile the turn graph. A fresh MemorySaver is used unless a checkpointer is given."""
    g = StateGraph(TurnState)
    for name, fn in N.NODE_FUNCS.items():
        g.add_node(name, fn)
    g.add_edge(START, "input_guard")
    g.add_conditional_edges("input_guard", N.r_after_input_guard, ["router", "finalize"])
    g.add_conditional_edges("router", N.r_after_router, ["planner", "finalize"])
    g.add_edge("planner", "tools")
    g.add_edge("tools", "responder")
    g.add_conditional_edges("responder", N.r_after_responder, ["verifier", "fallback"])
    g.add_conditional_edges("verifier", N.r_after_verifier, ["output_guard", "reviser", "fallback"])
    g.add_conditional_edges("reviser", N.r_after_reviser, ["verifier", "fallback"])
    g.add_edge("fallback", "output_guard")
    g.add_conditional_edges("output_guard", N.r_after_output_guard, ["confirm_gate", "finalize"])
    g.add_edge("confirm_gate", "finalize")
    g.add_edge("finalize", END)
    return g.compile(checkpointer=checkpointer or MemorySaver())


@lru_cache(maxsize=1)
def default_graph():
    """The process-wide compiled graph; its MemorySaver keeps every session's thread."""
    return build_graph()


def _graph(session):
    if session.graph is None:
        session.graph = default_graph()
    return session.graph


def _config(session):
    return {"configurable": {"thread_id": session.id, "session": session}}


def _write_counts(store):
    """Row counts of the tables a confirmed action writes; unchanged during a turn = HITL respected."""
    with store.tx() as db:
        return tuple(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                     for table in ("meetup", "invitation", "option", "booking"))


def _public(state_or_result, session, trace_id=None):
    s = state_or_result
    calls = [{k: c[k] for k in ("tool", "args", "ok", "summary", "latency_ms")} for c in s.get("tool_calls") or []]
    return {"turn": s.get("turn", session.turns), "reply": s.get("reply", ""), "intent": s.get("intent", ""),
            "slots": s.get("slots") or {}, "outcome": s.get("outcome", "answered"), "tool_calls": calls,
            "citations": list(s.get("citations") or []), "listings": list(s.get("listings") or []),
            "verified": bool(s.get("verified")), "revisions": int(s.get("revisions") or 0),
            "guard": dict(s.get("guard") or {"input": "ok", "output": "ok"}),
            "pending_action": s.get("pending_action"), "mode": session.mode, "model": s.get("model"),
            "trace_id": trace_id, "nodes": list(s.get("nodes") or []), "failure_injected": s.get("failure")}


def _record(session, message, result):
    session.history.append({"role": "user", "text": message, "result": None})
    session.history.append({"role": "assistant", "text": result["reply"], "result": result})


def run_turn(session: AgentSession, message: str, failure=_SESSION_DEFAULT) -> dict:
    """Run one user message through the graph inside activity.action("agent_turn"). Returns the §4 dict.

    failure: None | "Timeout" | "Unsupported citation" | "Invalid JSON" for this turn only (default: session.failure).
    """
    failure = check_failure(session.failure if failure is _SESSION_DEFAULT else failure)
    session.turns += 1
    graph = _graph(session)
    checks = {}

    def turn():
        before = _write_counts(session.store)
        inputs = copy.deepcopy(PER_TURN_DEFAULTS)
        inputs.update(message=message, turn=session.turns, mode=session.mode, failure=failure,
                      model="mock" if session.mode != "codex" else None)
        state = graph.invoke(inputs, _config(session))
        checks["hitl_respected"] = _write_counts(session.store) == before
        result = _public(state, session)
        session.activity.tag(intent=result["intent"], outcome=result["outcome"], mode=session.mode,
                             verified=result["verified"], failure_injected=failure or "none")
        return result

    result = session.activity.action("agent_turn", turn, {"mode": session.mode, "turn": session.turns,
                                                           "message_length": len(message),
                                                           "failure_injected": failure})
    result["trace_id"] = session.activity.events[-1]["trace_id"] if session.activity.events else None
    guard = result["guard"]
    if "verifier" in result["nodes"]:  # clarify/refusal replies are fixed text and never reach the verifier
        session.activity.feedback("verified", result["verified"])
    session.activity.feedback("guard_ok", guard.get("input") == "ok" and guard.get("output") == "ok")
    session.activity.feedback("hitl_respected", bool(checks.get("hitl_respected", True)))
    if result["pending_action"]:
        session.pending[result["pending_action"]["id"]] = result["pending_action"]
    _record(session, message, result)
    return result


def _lookup(session, action_id):
    if action_id in session.cancelled:
        raise RuleError("This action was cancelled.")
    pending = session.pending.get(action_id) or session.done.get(action_id)
    if not pending:
        raise RuleError("Unknown action.")
    return pending


def _remember(session, **values):
    """Update the thread memory after a confirmed action (so "book it" refers to the new meetup)."""
    graph, config = _graph(session), _config(session)
    snapshot = graph.get_state(config)
    if not snapshot or not snapshot.values:
        return
    memory = {**empty_memory(), **(snapshot.values.get("memory") or {}), **values}
    graph.update_state(config, {"memory": memory}, as_node="finalize")


def confirm_action(session: AgentSession, action_id: str) -> dict:
    """Run a pending action through the Store (which re-checks permissions). Retrying the same id is idempotent."""
    pending = _lookup(session, action_id)
    session.turns += 1
    replay = action_id in session.done

    def run():
        args = dict(pending["args"])
        if args.get("actor", session.actor) != session.actor:
            raise RuleError("This action belongs to another profile.")
        args["actor"] = session.actor
        started = time.perf_counter()
        with session.activity.span("execute_" + pending["kind"], "TOOL", {"action_id": action_id}) as span:
            if pending["kind"] == "create_meetup":
                args["action_id"] = action_id  # idempotency key: a retried confirm returns the same meetup
                meetup = session.store.create_meetup(**args)
                outcome = {"kind": "create_meetup", "meetup_id": meetup, "listing": args["listing"],
                           "invitees": args["invitees"]}
                summary = pending["summary"]
                reply = (f"Invitation sent to {', '.join(summary['invitees'])} for {summary['listing']}. "
                         "They can vote on the proposed times in Meetups.")
                tool = "store.create_meetup"
            elif pending["kind"] == "book":
                code = session.store.book(session.actor, args["meetup"], int(args["party"]))
                outcome = {"kind": "book", "booking_id": code, "meetup_id": args["meetup"], "party": args["party"]}
                reply = f"Booked for {args['party']}. Confirmation code: {code} (simulated provider)."
                tool = "store.book"
            else:
                raise RuleError(f"Unknown action kind {pending['kind']!r}.")
            session.activity.output(span, {"ok": True, "replay": replay})
        latency = round((time.perf_counter() - started) * 1000, 2)
        intent = "plan_meetup" if pending["kind"] == "create_meetup" else "book"
        state = {"turn": session.turns, "reply": reply, "intent": intent, "slots": {}, "outcome": "action_done",
                 "tool_calls": [{"tool": tool, "args": {k: v for k, v in args.items() if k != "actor"}, "ok": True,
                                 "summary": f"{pending['kind']} done" + (" (replayed)" if replay else ""),
                                 "latency_ms": latency}],
                 "listings": [args["listing"]] if pending["kind"] == "create_meetup" else [],
                 "verified": True, "guard": {"input": "ok", "output": "ok"}, "pending_action": None,
                 "model": None, "nodes": ["confirm_action"]}
        result = _public(state, session)
        result["action_result"] = {**outcome, "replay": replay}
        session.activity.tag(intent=intent, outcome="action_done", mode=session.mode)
        return result

    result = session.activity.action("agent_confirm", run, {"action_id": action_id, "kind": pending["kind"]})
    result["trace_id"] = session.activity.events[-1]["trace_id"] if session.activity.events else None
    session.activity.feedback("hitl_respected", True)
    session.pending.pop(action_id, None)
    session.done[action_id] = pending
    if pending["kind"] == "create_meetup":
        _remember(session, last_meetup=result["action_result"]["meetup_id"],
                  focus_listing=result["action_result"]["listing"])
    _record(session, f"[confirm {action_id[:8]}]", result)
    return result


def cancel_action(session: AgentSession, action_id: str) -> dict:
    """Drop a pending action without writing anything."""
    if action_id not in session.pending:
        raise RuleError("Unknown action, or it was already confirmed or cancelled.")
    pending = session.pending.pop(action_id)
    session.cancelled.add(action_id)
    session.turns += 1
    intent = "plan_meetup" if pending["kind"] == "create_meetup" else "book"
    what = "invitation" if pending["kind"] == "create_meetup" else "booking"
    result = _public({"turn": session.turns, "reply": f"Cancelled. The {what} was not sent or made.",
                      "intent": intent, "outcome": "cancelled", "verified": True, "nodes": ["cancel_action"]},
                     session)
    _record(session, f"[cancel {action_id[:8]}]", result)
    return result


def available_modes():
    """("mock",) or ("mock", "codex") depending on whether Codex is signed in."""
    return ("mock", "codex") if llm.available() else ("mock",)

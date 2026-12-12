"""Event Finder agent: a LangGraph turn workflow over permission-checked tools (docs/agent-design.md).

    from event_finder.agent import AgentSession, run_turn, confirm_action, cancel_action
    session = AgentSession(store, actor, activity, mode="mock")   # or "codex"; default from EVENT_FINDER_LLM
    result = run_turn(session, "Find a quiet free walk in Brooklyn this Saturday")

Failure injection (demo/eval; no model call is spent): AgentSession(..., failure="Timeout") for every turn, or
run_turn(session, text, failure="Unsupported citation") for one turn. FAILURES lists the kinds; the turn result
carries "failure_injected".
"""
from .graph import build_graph, cancel_action, confirm_action, run_turn
from .state import FAILURES, INTENTS, NODES, OUTCOMES, AgentSession, TurnState

__all__ = ["AgentSession", "TurnState", "FAILURES", "INTENTS", "NODES", "OUTCOMES", "build_graph", "run_turn",
           "confirm_action", "cancel_action"]

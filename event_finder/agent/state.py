"""Turn state, session and constants shared by the agent graph (docs/agent-design.md §1, §4, §5)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, TypedDict
from uuid import uuid4

from .. import llm

INTENTS = ("outing_guide", "review_summary", "find_people", "plan_meetup", "book", "my_plans",
           "clarify", "out_of_scope")
OUTCOMES = ("answered", "needs_confirmation", "clarify", "refused", "fallback", "action_done", "cancelled")
NODES = ("input_guard", "router", "planner", "tools", "responder", "verifier", "reviser", "fallback",
         "output_guard", "confirm_gate", "finalize")
MAX_REVISIONS = 1
# Supported failure injection (docs/agent-design.md): simulate a model failure in the responder/reviser without
# spending a model call, to demonstrate and test the fallback. None = no injection.
FAILURES = ("Timeout", "Unsupported citation", "Invalid JSON")
MAX_PLAN_STEPS = 4

# Fields that describe ONE turn. run_turn passes all of them fresh, so values checkpointed from the previous
# turn never leak into this one. `memory` and `history` are left out of the input and persist via MemorySaver.
PER_TURN_DEFAULTS: dict[str, Any] = {
    "message": "", "turn": 0, "mode": "mock", "nodes": [], "intent": "", "slots": {}, "clarify_question": "",
    "router_source": "", "plan": [], "tool_calls": [], "results": {}, "retrieved_reviews": [],
    "retrieved_listings": [], "listing_rows": {}, "people": [], "pending_action": None,
    "draft": {}, "reply": "", "citations": [], "listings": [], "verified": False, "problems": [],
    "revisions": 0, "responder_error": "", "guard": {"input": "ok", "output": "ok"}, "outcome": "",
    "model": None, "fallback_reason": "", "failure": None,
}


class TurnState(TypedDict, total=False):
    # input
    message: str
    turn: int
    mode: str
    failure: str | None           # injected model failure for this turn (FAILURES) or None
    # path + routing
    nodes: list[str]
    intent: str
    slots: dict
    clarify_question: str
    router_source: str            # "rules" | "codex" | "rules (codex failed: ...)"
    # planning + tools
    plan: list[dict]
    tool_calls: list[dict]
    results: dict                 # tool name -> last result (JSON-safe)
    retrieved_reviews: list[str]  # review ids returned by tools this turn
    retrieved_listings: list[str] # listing ids returned by tools this turn
    listing_rows: dict            # listing id -> JSON-safe listing facts from tools
    people: list[dict]
    pending_action: dict | None
    # answer
    draft: dict
    reply: str
    citations: list[str]
    listings: list[str]
    verified: bool
    problems: list[str]
    revisions: int
    responder_error: str
    guard: dict
    outcome: str
    model: str | None
    fallback_reason: str
    # persisted across turns (thread memory)
    memory: dict                  # {"last_listings", "focus_listing", "last_meetup", "last_person", "clarify",
                                  #  "pending_id": the last action awaiting Confirm (looked up in session.pending),
                                  #  "offered_times": {"person", "listing", "options": [iso], "fresh": offered
                                  #  on the previous turn} - the shared times last shown, for "let's do 11"}
    history: list[dict]           # [{"role", "text"}], last few turns, for the codex router


def empty_memory() -> dict:
    return {"last_listings": [], "focus_listing": None, "last_meetup": None, "last_person": None,
            "clarify": None, "pending_id": None, "offered_times": None}


@dataclass
class AgentSession:
    """One conversation. `id` is the LangGraph thread_id, so the checkpointer keeps memory per session."""
    store: Any
    actor: str
    activity: Any
    mode: str | None = None
    id: str = field(default_factory=lambda: uuid4().hex)
    history: list = field(default_factory=list)       # [{"role", "text", "result"}]
    pending: dict = field(default_factory=dict)       # action_id -> PendingAction (awaiting confirm)
    done: dict = field(default_factory=dict)          # action_id -> PendingAction already confirmed
    cancelled: set = field(default_factory=set)
    turns: int = 0
    graph: Any = None                                 # compiled graph; defaults to the shared one
    failure: str | None = None                        # default injected failure for every turn (FAILURES)

    def __post_init__(self):
        self.mode = self.mode if self.mode in llm.MODES else llm.mode()
        self.failure = check_failure(self.failure)


def check_failure(failure):
    """Normalise a failure-injection value: None / "" / "None" -> None; else one of FAILURES (ValueError otherwise)."""
    if failure in (None, "", "None"):
        return None
    if failure not in FAILURES:
        raise ValueError(f"unknown failure {failure!r}; expected None or one of {FAILURES}")
    return failure

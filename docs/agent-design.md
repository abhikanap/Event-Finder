# 🤖 Event Finder agent: design contract

This is the shared contract for the agentic layer. Several build agents implement it in parallel, so names, shapes and file ownership here are binding. The finished user documentation lives in `docs/agent.md`; this file is the spec it is written from.

The agent follows Ideation.md's **"Assistant orchestration"**: it reads only what the signed-in user may see, treats reviews and listing text as source material, validates every reference, falls back to regular search when the model fails, and puts sending and booking behind application actions that need the user's confirmation and are safe to retry. It also follows the Kartify pattern: LangGraph sub-agents, each with one job, a verifier, a guard, human-in-the-loop, and one MLflow trace per turn.

## 1. Graph

```mermaid
flowchart TD
    In([user message]) --> IG[input_guard]
    IG -->|blocked| Fin
    IG --> R[router]
    R -->|clarify / out_of_scope| Fin
    R --> P[planner]
    P --> T[tools]
    T --> RS[responder]
    RS --> V[verifier]
    V -->|failed, revisions < 1| RV[reviser]
    RV --> V
    V -->|failed again| FB[fallback]
    V --> G[output_guard]
    FB --> G
    G --> A{action proposed?}
    A -->|yes| HITL[confirm_gate: pending_action]
    A -->|no| Fin
    HITL --> Fin([finalize])
    RS -->|model error| FB
    RV -->|model error| FB
```

| Node | Job | Mock mode | Codex mode |
| --- | --- | --- | --- |
| `input_guard` | Blocks prompt injection aimed at the agent, requests for other people's private data (favorites, exact schedules), dating, or harassment. Answers with a polite refusal. | rules | rules (no model) |
| `router` | Picks one **intent** (§3) and extracts slots: boroughs, activity, price, date, listing reference, person reference, party size. | `assistant.parse_request` + keyword rules | codex with a strict JSON schema; falls back to mock rules on error |
| `planner` | Turns intent + slots into an ordered list of tool calls (at most 4). | fixed plan per intent | fixed plan per intent (deterministic for safety) |
| `tools` | Runs the plan with `ToolContext`; records each call. Read tools run directly; **action tools never run here**. They only build a `pending_action`. | same | same |
| `responder` | Writes the reply from tool results only, citing review IDs. | template | codex with a strict JSON schema `{reply, citations[]}` |
| `verifier` | Code checks: every cited ID was retrieved by a tool this turn; every listing named exists in tool results; prices, times and boroughs in the reply match the tool data; no private fields leak. | code | code |
| `reviser` | One retry with the verifier's problems listed. | template retry | codex retry |
| `fallback` | Regular search results with a plain explanation (Ideation: "Use regular search and planning when the model times out or returns invalid output"). | — | — |
| `output_guard` | Final privacy check (no other person's favorites, exact availability, or unshared fields); escapes Markdown. | code | code |
| `confirm_gate` | If a tool produced a `pending_action`, stop and ask the user to confirm the **exact** action. | — | — |
| `finalize` | Builds the turn result (§4), logs feedback. | — | — |

Use `langgraph.graph.StateGraph` with a `TurnState` TypedDict and `MemorySaver` keyed by `thread_id = session.id`, so conversation history persists across turns. Conditional edges are named `r_after_<node>`. The compiled graph must be importable as `event_finder.agent.graph.build_graph()`.

## 2. Tools (`event_finder/agent/tools.py`)

Every tool is a plain function `fn(ctx: ToolContext, **args) -> dict`, registered in `TOOLS: dict[str, ToolSpec]`.

```python
@dataclass
class ToolContext:
    store: Store          # event_finder.store.Store
    actor: str            # signed-in profile id
    activity: Activity    # event_finder.tracking.Activity (for spans)
    now: datetime         # store.clock()

@dataclass
class ToolSpec:
    name: str
    fn: Callable
    kind: str             # "read" | "action"
    description: str
    args: dict            # JSON-schema-like {arg: {"type":..., "required": bool}}
```

| Tool | Kind | Wraps | Returns (keys) |
| --- | --- | --- | --- |
| `search_listings` | read | `store.search` (+ quiet filter) | `listings: [{id,title,kind,borough,activity,price,starts,rating,source,source_url,quiet}]`, `filters` |
| `get_listing` | read | catalog lookup | `listing` or `error` |
| `review_evidence` | read | `assistant.evidence`, `evidence_level` | `listing_id, level, review_count, themes:[{topic,pattern,sources:[{id,sentiment,quote}]}]` |
| `suggest_people` | read | `store.people(actor)` | `people:[{id,name,reason}]`. Shared info only; never favorites or exact availability |
| `my_connections` | read | store connections for actor | `connections:[{id,name,status}]` |
| `shared_times` | read | `store.suggested_windows` + `assistant.next_options` | `options:[iso…]`, `windows_shared: int`. Requires an accepted connection **and** `schedule_share` on both sides; otherwise `{"options": [], "reason": ...}` |
| `my_meetups` | read | `store.meetups(actor)` (+ `store.meetup` for detail) | `meetups:[{id,title,state,selected,role}]` |
| `propose_meetup` | **action** | builds a pending `create_meetup` | `pending_action` (§5). Never writes |
| `book_listing` | **action** | builds a pending `book` | `pending_action` (§5). Never writes |

Every tool call runs inside `ctx.activity.span(name, "TOOL" or "RETRIEVER", inputs)`. Read tools must enforce the same permissions as the UI: they call Store methods that check access, never raw SQL.

## 3. Intents

`outing_guide`, `review_summary`, `find_people`, `plan_meetup`, `book`, `my_plans`, `clarify` (missing a required slot: ask one question), `out_of_scope` (anything outside friendship outings in NYC, including dating).

## 4. Public API (`event_finder/agent/__init__.py`)

```python
from event_finder.agent import AgentSession, run_turn, confirm_action, cancel_action

session = AgentSession(store, actor, activity, mode="mock")  # or "codex"; default from EVENT_FINDER_LLM
result = run_turn(session, "Find a quiet free walk in Brooklyn this Saturday")
```

`run_turn` returns a dict:

```python
{
  "turn": int,
  "reply": str,                    # Markdown-safe text shown to the user
  "intent": str,                   # §3
  "slots": dict,
  "outcome": "answered" | "needs_confirmation" | "clarify" | "refused" | "fallback" | "action_done" | "cancelled",
  "tool_calls": [{"tool": str, "args": dict, "ok": bool, "summary": str, "latency_ms": float}],
  "citations": [review_id, ...],
  "listings": [listing_id, ...],   # listings the reply refers to
  "verified": bool,                # verifier passed (after at most one revision)
  "revisions": int,
  "guard": {"input": "ok" | "<reason>", "output": "ok" | "<reason>"},
  "pending_action": PendingAction | None,
  "mode": "mock" | "codex",
  "model": str | None,
  "trace_id": str | None,
  "nodes": [str, ...],             # node path actually taken, in order
}
```

`confirm_action(session, action_id) -> result-dict` with `outcome="action_done"` and `"action_result": {...}`. It re-checks permissions in the Store and uses `action_id` as the idempotency key, so a retried confirm never duplicates (`store.create_meetup(..., action_id=...)`, `store.book` is already idempotent). `cancel_action(session, action_id)` returns `outcome="cancelled"`. Confirming an unknown or cancelled id raises `RuleError`. **Confirming an id that is already done replays it** (decided in round 3): it returns the same result with `action_result.replay = True` and writes nothing, so a double click or network retry is harmless.

`AgentSession` holds `id` (uuid hex, used as `thread_id`), `store`, `actor`, `activity`, `mode`, `history` (list of `{role, text, result}`), `pending: dict[action_id, PendingAction]`.

### 4.1 Failure injection (added in round 3)

`AgentSession(..., failure=None)` sets a failure for every turn. `run_turn(session, text, failure=...)` overrides it for one turn; an explicit `None` turns it off for that turn. The kinds are `FAILURES = ("Timeout", "Unsupported citation", "Invalid JSON")`. An injected turn **never spends a model call**: the router uses the rule router (`router_source = "rules (failure injected)"`), and the responder raises or drafts before any mock or codex call.

| Kind | Node path | Result |
| --- | --- | --- |
| `Timeout` | responder → fallback | `outcome="fallback"` |
| `Invalid JSON` | responder → fallback | `outcome="fallback"` |
| `Unsupported citation` | responder → verifier ✗ → reviser (same injection, so it fails too) → fallback | `outcome="fallback"`, `revisions=1` |

Every result carries `"failure_injected": str | None`. It is also recorded as a span input and as the trace tag `failure_injected` (`"none"` when nothing is injected). The Agent page has a "Simulate model failure" selector, and the agent eval uses the option instead of monkeypatching.

## 5. Human in the loop

```python
PendingAction = {
  "id": str,                       # uuid hex; doubles as the Store action_id
  "kind": "create_meetup" | "book",
  "summary": {                     # everything the user must see before confirming (Ideation "Booking")
     # create_meetup: listing title, public meeting point, invitees (names), proposed times (NY), message
     # book: venue, time (NY), party size, total price, cancellation terms
  },
  "args": dict,                    # exact Store arguments that will run on confirm
}
```

The agent **never** sends an invitation or books without `confirm_action`. Only mutual connections can be invited. Booking only works for confirmed meetups the actor organizes (Store rules).

## 6. Tracing and logs

One `activity.action("agent_turn", ...)` per `run_turn` (root span). Each node gets a child span (`CHAIN`, with `LLM` for responder/router in codex mode); each tool a `TOOL`/`RETRIEVER` span. Trace tags include `intent`, `outcome`, `mode` and `verified` (set with `mlflow.update_current_trace` when tracing is on). Feedback per turn: `verified` (bool), `guard_ok` (bool), `hitl_respected` (bool: no write without confirm). `confirm_action` is its own `activity.action("agent_confirm")`.

## 7. File ownership (build round 3)

| Agent | Owns |
| --- | --- |
| Q · Agent tools | `event_finder/agent/tools.py`, `event_finder/agent/guards.py`, `tests/test_agent_tools.py` |
| R · Agent graph | `event_finder/agent/__init__.py`, `state.py`, `nodes.py`, `graph.py`, `prompts.py`, `tests/test_agent_graph.py` |
| S · Agent UI | `ui/pages/agent.py`, the `app.py` nav entry, `tests/test_ui_agent.py` |
| U · Agent scenarios and eval | `scenarios/agent_catalog.py`, `scenarios/agent_runner.py`, `evals/agent_cases.json`, `evals/run_agent_eval.py`, `tests/test_agent_scenarios.py` |
| T · Documentation (starts when the first of Q/R/S/U finishes) | `docs/*.md`, `README.md`, `deck/`, `docs/build_agent_doc.py` |
| Coordinator | `progress.md`, `requirements*.txt`, this file |

# Architecture

This is the [Ideation.md](journey/ideation.md) system design, adapted for a Python course demo. The Next.js server
becomes Streamlit pages that call shared Python modules. The language model becomes a deterministic mock
responder (an optional Codex-subscription model can replace it). MLflow is added for tracing, and a LangGraph agent
sits on top of the same modules.

```mermaid
flowchart TB
    Browser["Browser"]
    subgraph App["Streamlit app (app.py)"]
        Sidebar["Sidebar: demo-account switcher, reset, tracing status"]
        Pages["Pages: Discover · Agent · Favorites · Assistant · People · Meetups · Profile · Observability"]
    end
    subgraph Core["event_finder package (shared rules)"]
        Store["store.py: search, matching, connections, meetups, polls, RSVPs, booking, reset"]
        Assistant["assistant.py: outing guide + invitation draft"]
        Agent["agent/: LangGraph graph, 9 tools, guards, verifier, HITL"]
        LLM["llm.py: optional Codex model (call_json)"]
        Tracking["tracking.py: Activity, logs, spans, metrics, feedback"]
        Fixtures["fixtures.py: synthetic seed data"]
        Calendar["calendar.py: .ics export"]
    end
    Seeds["data/*.json"] --> Fixtures
    Fixtures --> Store
    Browser --> Sidebar
    Browser --> Pages
    Pages --> Store
    Pages --> Assistant
    Pages -->|"run_turn / confirm_action"| Agent
    Agent -->|"permission-checked reads; writes only on confirm"| Store
    Agent -->|"parse_request, evidence, next_options"| Assistant
    Agent -->|"agent_turn: node + tool spans, feedback"| Tracking
    Agent -.->|"codex mode: router + responder"| LLM
    Assistant -.->|"codex mode"| LLM
    Pages --> Calendar
    Pages -->|"one action per click"| Tracking
    Assistant -->|"retrieve listings / availability"| Store
    Assistant -->|"RETRIEVER, LLM, CHAIN, TOOL spans"| Tracking
    Assistant <-->|"draft"| Mock["Mock responder (failure injection)"]
    Store --> DB[("SQLite: runs/event_finder.db")]
    Tracking --> Log["runs/logs/app.log"]
    Tracking -.->|"only when MLFLOW_TRACKING_URI is set"| MLflow[("MLflow server :5056")]
    Runner["scenarios/runner.py"] --> Store
    Runner --> Assistant
    Runner -->|"suite=True"| Tracking
    Runner --> Results["runs/scenarios/*.json + scenarios/published/latest.json"]
    Cases["evals/cases.json (labelled requests)"] --> Eval["evals/run_eval.py"]
    Eval --> Assistant
    Eval -->|"retry checks"| Store
    Eval -->|"experiment event-finder-evals"| Tracking
    Eval --> Report["runs/evals/*.json + evals/published/latest.json"]
    AgentRunner["scenarios/agent_runner.py + evals/run_agent_eval.py"] --> Agent
    AgentRunner --> AgentReport["scenarios/published/agent-latest.json + evals/published/agent-latest.json"]
```

| Component | Responsibility |
| --- | --- |
| `app.py` + `ui/` | Render the pages, keep the selected demo account in session state, and turn each click into a store or assistant call. Show `RuleError` messages to the user |
| `store.py` | All reads and writes. Enforces access to private meetups, state transitions (polling → confirmed / cancelled), one ballot per invitee, idempotent sends (`action_id`) and bookings. Writes use `BEGIN IMMEDIATE` transactions |
| `assistant.py` | Parses a request into filters, retrieves listings and reviews, asks the mock responder for a draft, checks that every citation is a retrieved review, and falls back to plain search results on a timeout or invalid output |
| `agent/` | The LangGraph agent ([agent.md](agent.md)): `graph.py` compiles the graph and exposes `run_turn`, `confirm_action`, `cancel_action`; `nodes.py`, `tools.py`, `guards.py`, `state.py`, `prompts.py` |
| `llm.py` | Optional Codex-subscription model. `call_json(prompt, schema)` is the single path for every model call (assistant and agent) ([llm-mode.md](llm-mode.md)) |
| `tracking.py` | One `Activity` per session or suite. Each `action()` is one log line and, when MLflow is on, one trace with metrics. `feedback()` attaches an assessment to the last trace |
| `scenarios/` | Scripted scenarios that run against the real store and assistant on a temporary database with a fixed clock |
| `evals/` | Labelled outing requests scored against what each request *should* mean (filters, citations, fallbacks, retries). Gates on core metrics and exits 1 on a regression |

## The assistant turn

```mermaid
flowchart TD
    Ask["User asks for an outing"] --> Parse["parse_request: boroughs, activities, max price, day, quiet"]
    Parse --> Retrieve["retrieve_listings (RETRIEVER)"]
    Retrieve --> Any{"Any matches?"}
    Any -->|No| Empty["outcome=no_matches, grounded=true"]
    Any -->|Yes| Draft["mock_responder or codex_responder (LLM)"]
    Draft -->|Timeout| Fallback["outcome=fallback, grounded=false: regular results"]
    Draft --> Validate["validate_citations (CHAIN)"]
    Validate -->|unsupported citation| Fallback
    Validate -->|valid| Show["outcome=recommended, grounded=true"]
```

The UI, the scenarios and the eval call the same functions. If a rule passes in a scenario, the same rule applies
in the app.

## The agent layer

The agent adds no rules of its own. It is a different way to reach the same `Store`, assistant helpers and tracking,
so a rule that holds on the Discover or Meetups page holds in the chat too.

```mermaid
flowchart LR
    subgraph Graph["event_finder/agent (LangGraph, one thread per AgentSession)"]
        IG["input_guard"] --> R["router"] --> P["planner"] --> T["tools"] --> RS["responder"] --> V["verifier"] --> OG["output_guard"] --> CG["confirm_gate"]
    end
    T -->|"read tools: search, people, meetups, shared times"| Store["store.py (access checks)"]
    T -->|"action tools build a pending_action only"| Pending["session.pending"]
    Pending -->|"confirm_action: create_meetup(action_id=...) / book"| Store
    T -->|"evidence, evidence_level, next_options, unknowns"| Assistant["assistant.py"]
    R -->|"parse_request (same parser)"| Assistant
    R -.->|"codex mode"| LLM["llm.call_json"]
    RS -.->|"codex mode"| LLM
    Graph -->|"agent_turn trace: CHAIN / LLM node spans, TOOL / RETRIEVER tool spans"| Tracking["tracking.Activity"]
```

| Shared piece | How the agent uses it |
| --- | --- |
| `Store` | Every tool calls a Store method as `session.actor` (`search`, `people`, `suggested_windows`, `meetups`, `meetup`, `booking_terms`, …), never raw SQL. Writes happen only in `confirm_action`, through `store.create_meetup(..., action_id=...)` and `store.book`, which re-check permissions and are idempotent |
| `assistant.py` | The router uses `parse_request` (the Assistant page's parser); tools use `evidence`, `evidence_level`, `next_options` and `unknowns` |
| `llm.py` | In Codex mode the router and responder call `llm.call_json` with strict schemas, the same path as the outing guide |
| `tracking.py` | `run_turn` is one `activity.action("agent_turn")`; each node and tool is a child span; `activity.tag` sets `intent` / `outcome` / `mode` / `verified`; `activity.feedback` writes `verified`, `guard_ok`, `hitl_respected` ([observability.md](observability.md#agent-traces)) |
| Scenarios and evals | `scenarios/agent_runner.py` and `evals/run_agent_eval.py` drive the public API on a temp DB with the fixed clock and count write-table rows around every turn |

The interactive graph, generated from the code, is [agent_workflow.html](agent_workflow.html).

## The eval loop

Scenarios check that rules hold; the eval measures how *good* the assistant's answers are. It is the loop to run
after every change to `assistant.py`, the parser or the seed data:

```mermaid
flowchart LR
    Change["Change assistant.py / data"] --> Run["python -m evals.run_eval"]
    Run --> Score["Score each case against its labels:<br/>filter_respect · citation_validity · fallback_correct<br/>unknowns_surfaced · retry_idempotent"]
    Score --> Gate{"Core gates at 1.0?"}
    Gate -->|No: exit 1| Inspect["Read violations in runs/evals/&lt;ts&gt;.json<br/>or the case traces in event-finder-evals"]
    Inspect --> Change
    Gate -->|Yes| Publish["evals/published/latest.json<br/>(probe cases show what to improve next)"]
```

Each run uses a fresh temporary store and the fixed clock in `cases.json`, so results are reproducible. See
[evaluation.md](evaluation.md) for the metrics and how to read the report.

## Differences from the Ideation design

| Ideation | This demo |
| --- | --- |
| Next.js + TypeScript server modules | Streamlit pages + the `event_finder` Python package |
| Sign-in and access checks on routes | Demo-account switcher. Access checks are still enforced in `store.py`, for every call |
| Language model client | Deterministic mock responder with failure injection; optional Codex subscription via `llm.py` |
| Assistant orchestration | `assistant.py` for the outing guide, plus the LangGraph agent in `event_finder/agent/` (guards, verifier, confirmation before sending or booking) |
| Listing import from a provider | Synthetic JSON seed data in `data/` |
| (not specified) | Logs + MLflow tracing + scripted scenario suites + a labelled assistant-quality eval |

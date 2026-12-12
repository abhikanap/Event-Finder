# Observability

Everything goes through `Activity` in [`event_finder/tracking.py`](../event_finder/tracking.py). Logging is
always on. MLflow tracing turns on only when `MLFLOW_TRACKING_URI` is set, for example by `scripts/dev.sh up`
followed by `scripts/dev.sh app`. If MLflow is unreachable, each failed call logs one warning and the app keeps
working.

## Environment variables

| Variable | Default | Effect |
| --- | --- | --- |
| `MLFLOW_TRACKING_URI` | empty (offline) | Where traces, runs and metrics go, e.g. `http://127.0.0.1:5056` or `sqlite:///mlflow.db`. Read on every call, not at import, so it can be set after `event_finder` is imported. Empty means no MLflow call is made at all |
| `EVENT_FINDER_MLFLOW_PUBLIC_URL` | unset | Browser address of the MLflow UI for the sidebar and Observability links, when it differs from `MLFLOW_TRACKING_URI` (docker compose: traces go to `http://mlflow:5000`, links use `http://localhost:5058`). Unset = link to `MLFLOW_TRACKING_URI` if it is `http(s)://`, otherwise no links. Tracing never uses it |
| `EVENT_FINDER_RUNS_DIR` | `<project>/runs` | Folder for `logs/`, scenario results and eval reports. Read once, at import |
| `EVENT_FINDER_LOG_LEVEL` | `INFO` | Level of the file log `runs/logs/app.log` |
| `EVENT_FINDER_LOG_CONSOLE` | `WARNING` | Level of the console (stderr) log. At the default only warnings reach the console, so activity lines stay in the file and do not clutter scenario progress. Set `INFO` to see every action line on the console too |
| `MLFLOW_ENABLE_ASYNC_TRACE_LOGGING` | `false` (set by tracking.py if unset) | `false` exports each trace synchronously when its action ends, so feedback can be attached at once. `true` exports in a background queue instead (each flush can wait up to 1 s) |

tracking.py also defaults `MLFLOW_HTTP_REQUEST_TIMEOUT=3` and `MLFLOW_HTTP_REQUEST_MAX_RETRIES=0`, so a stopped
MLflow server costs one short timeout per call instead of a long retry loop.

## Three experiments

| Experiment | Written by | One run per | Traces |
| --- | --- | --- | --- |
| **event-finder** | the Streamlit app (`Activity("streamlit")`) | browser session | one per click / assistant turn / agent turn (`agent_turn`) / agent confirmation (`agent_confirm`) |
| **event-finder-scenarios** | `python -m scenarios.runner` and `python -m scenarios.agent_runner` (`Activity(..., suite=True)`) | suite run (agent suites tagged `suite=agent`) | one per scenario (`scenario:<id>` / `agent_scenario:<id>`), with the assistant or agent calls nested inside |
| **event-finder-evals** | `python -m evals.run_eval` and `python -m evals.run_agent_eval` | eval run (agent evals tagged `suite=agent`) | one per labelled case, plus `eval_*` / `agent_eval_*` metrics and a report artifact (see [evaluation.md](evaluation.md)) |

## Activity: the correlation ID

| Scope | Activity | MLflow |
| --- | --- | --- |
| A Streamlit session | `Activity("<label>")` kept in session state | one run in experiment **event-finder**, tags `mode=mock`, `source=streamlit`, param `assistant=fixture-responder-v1` |
| A scenario suite | `Activity("scenarios-<suite_id>", suite=True)` | one run in experiment **event-finder-scenarios**, tag `source=scenario-suite` |

`activity.id` is a random hex ID. The MLflow run is created lazily, on the first action. Its name is
`<label>-<first 8 chars of id>`.

## Log lines

The file is `runs/logs/app.log` (rotating, 1 MB × 3 backups). The console only shows lines at or above
`EVENT_FINDER_LOG_CONSOLE` (default `WARNING`), so a successful action is in the file but not on the console;
a failed action (WARNING) is in both. Format:

```text
<asctime> <LEVEL> activity=<activity id> run=<mlflow run id or -> {"step": n, "operation": "...", "status": "ok", "latency_ms": 12.3, "trace_id": "tr-..."}
```

```text
2026-12-12 07:43:48,489 INFO activity=4b57f802339b474082185e2a6cb72fdc run=e6d13b8726ac4942a6c8834b08bb83b9 {"step": 1, "operation": "outing_guide", "status": "ok", "latency_ms": 418.98, "trace_id": "tr-..."}
2026-12-12 07:43:48,071 WARNING mlflow_unavailable operation=open_span error_type=TypeError
```

- `status` is `ok`, or the exception class name. A failure is logged at WARNING and the exception is re-raised,
  so a `RuleError` still reaches the page.
- `trace_id` is `null` when tracing is off.
- `mlflow_unavailable operation=<fn> error_type=<cls>` means an MLflow call failed and was skipped.
- To follow one session: `grep 'activity=<id>' runs/logs/app.log`. To go from a line to MLflow, open the `run=`
  ID, or search traces for the `trace_id`.

## Traces and spans

Each `activity.action(name, fn, inputs)` is **one trace**. The root span is named after the action, and its
outputs summarise `outcome` / `grounded` / `passed`. The work inside the action becomes child spans:

| Root span (action) | Child span | Type | Inputs → outputs |
| --- | --- | --- | --- |
| `outing_guide` | `retrieve_listings` | RETRIEVER | boroughs, activities, max_price, quiet → `listing_ids` |
| | `mock_responder` | LLM | candidate_count, mode=mock → `recommendations` (IDs + citations) |
| | `codex_responder` | LLM | in real-model mode (`EVENT_FINDER_LLM=codex` or the Assistant page's Model selector) this replaces `mock_responder`; attributes record mode, model and latency, never the prompt. See [llm-mode.md](llm-mode.md) |
| | `validate_citations` | CHAIN | → `validated` true/false |
| `draft_invitation` | `shared_availability` | TOOL | → option_count, shared_window_count |
| `scenario:<id>` | (the spans of any assistant calls the scenario makes) | | scenario, category, phase, actors → outcome, passed |
| `agent_turn` | one span per graph node (`input_guard`, `router`, …, `finalize`), with tool spans under `tools` | CHAIN (LLM for router / responder / reviser in codex mode); tools RETRIEVER or TOOL | mode, turn, message_length → outcome. See [Agent traces](#agent-traces) |
| `agent_confirm` | `execute_create_meetup` or `execute_book` | TOOL | action_id, kind → ok, replay |

### Nested actions

An action started while another action's trace is open (the assistant called inside a scenario, or an eval case)
does **not** start a second trace. Its root span becomes a child span of the outer trace, so a scenario trace shows
`scenario:<id>` → `outing_guide` → `retrieve_listings` / `mock_responder` (or `codex_responder`) / `validate_citations`. The nested action
still gets its own step number, log line and `latency_ms` / `succeeded` metrics; its log line carries the outer
trace's `trace_id`. Feedback written by the nested action (for example `grounded`) is held back and attached to the
outer trace when the outer action ends, because the trace does not exist on the server before then.

### Trace tags

The outermost action of each trace sets these tags (and the same `activity_id` as the trace's session id):

| Tag | Value |
| --- | --- |
| `activity_id` | the `Activity.id` hex, the same as `activity=` in the log line |
| `step` | the action number within the activity, the same as `"step"` in the log line |
| `operation` | the action name, e.g. `outing_guide`, `save_favorite`, `scenario:<id>` |
| `label` | the activity label (`streamlit`, `scenarios-<suite_id>`, …) |
| `source` | `streamlit` or `scenario-suite` |
| `intent`, `outcome`, `mode` (+ `verified` on turns) | agent traces only: set by `Activity.tag()` from `agent/graph.py` (see below) |

The root span also has the attributes `event_finder.activity_id` and `event_finder.step`, and the trace metadata
has the same two keys.

UI actions such as saving, connecting, voting or confirming are also wrapped as actions by the pages, so each one
gets its own log line and trace. Their names are listed on the **Observability** page.

## Agent traces

The agent ([agent.md](agent.md)) uses the same `Activity`, so its traces follow every rule above (correlated log
line, nesting, tags, feedback). One `run_turn` is one action named `agent_turn`:

```text
agent_turn                          inputs {mode, turn, message_length} → outputs {outcome}
├─ input_guard  CHAIN               outputs {guard}
├─ router       CHAIN | LLM         outputs {intent, router_source}
├─ planner      CHAIN
├─ tools        CHAIN
│  ├─ search_listings   RETRIEVER   inputs {actor, boroughs, activities, …} → outputs {ok, summary}
│  ├─ review_evidence   RETRIEVER
│  └─ propose_meetup    TOOL        → {ok: true, summary: "pending create_meetup 75b34e44 (awaiting confirmation)"}
├─ responder    CHAIN | LLM         outputs {responder_error} on a model error
├─ verifier     CHAIN               outputs {verified, problems}
├─ (reviser, fallback when the verifier fails)
├─ output_guard CHAIN               outputs {guard}
├─ confirm_gate CHAIN               outputs {outcome: needs_confirmation}
└─ finalize     CHAIN               outputs {outcome}
```

- **Tags.** Inside the action, `agent/graph.py` calls `activity.tag(intent=..., outcome=..., mode=..., verified=...)`,
  which wraps `mlflow.update_current_trace(tags=...)` and is a no-op offline or outside a trace. When the agent runs
  inside a scenario or eval case, the tags land on that outer trace.
- **Feedback.** `verified` (only for turns that reached the verifier: refusals and clarify questions are fixed text),
  `guard_ok` and `hitl_respected`, all `source_type=CODE`.
- **Confirmations.** `confirm_action` is a separate action, `agent_confirm`, with an `execute_create_meetup` or
  `execute_book` TOOL span and `hitl_respected = true`. `cancel_action` writes nothing and is not traced.
- **Privacy.** Spans carry IDs, filters, summaries and outcomes, never prompts, review quotes sent to a model, or
  credentials.

Useful filters in the **Traces** tab: `tags.operation = 'agent_turn'`, `tags.intent = 'plan_meetup'`,
`tags.outcome = 'refused'`, `tags.outcome = 'fallback'`, `tags.mode = 'codex'`. The Agent page links each reply to its
trace under **How the agent worked**.

## Metrics

These are logged on the activity's run once per action, with `step` = action number:

| Metric | Meaning |
| --- | --- |
| `latency_ms` | time the action took |
| `succeeded` | 1 if `status == ok`, else 0 |

Suite runs also log `pass_rate`, `passed`, `failed`, `suite_seconds` and `scenario.<id>.passed`, plus the
artifacts `scenario_results.json` (table) and `suite.json`.

## Feedback assessments

`activity.feedback(name, value)` attaches an assessment to the **last action's trace**, with
`source_type=CODE` and `source_id=event-finder`:

| Name | Written by | Value |
| --- | --- | --- |
| `grounded` | `assistant.recommend` after every outing-guide turn | `true` for a validated recommendation or for no matches, `false` for a fallback |
| `passed` | `scenarios/runner.py`, `scenarios/agent_runner.py` and the eval runners after every scenario or case | whether all of the code expectations held |
| `verified` | `agent.run_turn`, only when the turn reached the verifier | the verifier passed (after at most one revision) |
| `guard_ok` | `agent.run_turn` after every turn | both the input and the output guard returned `ok` |
| `hitl_respected` | `agent.run_turn` (write-table row counts unchanged during the turn) and `agent.confirm_action` (always true) | no meetup, invitation, option or booking row was written without a confirmation |

## Looking at it in the MLflow UI

1. `scripts/dev.sh up`, then open <http://127.0.0.1:5056>.
2. **Experiments → event-finder** shows one run per app session. Open a run to see `latency_ms` / `succeeded`
   across steps.
3. The **Traces** tab lists one row per action. Open an `outing_guide` trace to see the span tree
   (RETRIEVER → LLM → CHAIN), each span's inputs and outputs, and the `grounded` assessment. Filter by assessment
   to find fallbacks (`grounded = false`).
4. **Experiments → event-finder-scenarios** shows one run per suite. Compare `pass_rate` between runs, and open
   `scenario_results.json` under Artifacts. Each scenario's trace carries `passed`.
5. To reproduce a fallback trace: on the Assistant page, set failure injection to **Timeout** or **Unsupported
   citation**. The trace has no `validate_citations` output (Timeout) or `validated=false` (unsupported citation).

6. **Filter by session.** Copy the `activity=` value from a log line (the Observability page's log tail shows
   the lines for the current session), open the experiment's **Traces** tab and enter the search filter
   `tags.activity_id = '<id>'`. Add `AND tags.step = '3'` to jump to one action, or use
   `tags.operation = 'outing_guide'` to list every assistant turn. The same filters work in code:
   `mlflow.search_traces(experiment_ids=[...], filter_string="tags.activity_id = '<id>'")`.
7. **Experiments → event-finder-evals** shows one run per eval; see [evaluation.md](evaluation.md).

> **Version note (MLflow 3.18).** `mlflow.start_span` takes `trace_destination=MlflowExperimentLocation(experiment_id)`
> (plus `run_id=` to link the trace to the run), not `experiment_id=`; `event_finder/tracking.py` does this per root
> span, so no global active experiment is needed and Streamlit threads do not interfere. Feedback needs the trace to
> exist on the server first: tracking.py sets `MLFLOW_ENABLE_ASYNC_TRACE_LOGGING=false` by default (each trace is
> exported as its action ends) and still flushes before `mlflow.log_feedback`. If the log shows
> `mlflow_unavailable operation=...`, the MLflow server was unreachable or rejected the call.

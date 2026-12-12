# 🗽 Event Finder

[![ci](https://github.com/abhikanap/Event-Finder/actions/workflows/ci.yml/badge.svg)](https://github.com/abhikanap/Event-Finder/actions/workflows/ci.yml)

**A small demo app for adults new to New York City. You find a park, café, museum or public event, connect with
someone who shares your interests, and turn the idea into a meetup with a confirmed time, RSVPs and a calendar file.
An assistant suggests outings based on review evidence, and a LangGraph agent can do all of this in one conversation,
asking you to confirm before it sends or books anything. Every action is logged, can be traced in MLflow, and is
covered by scripted scenario tests and evals.**

This is a vibe-coded teaching demo. The product spec is [Ideation.md](docs/journey/ideation.md).

> **Change from the spec:** Ideation.md proposes a Next.js + TypeScript app. This course demo uses **Python,
> Streamlit and SQLite** instead, so learners can read the whole stack in one language. The rules sit in shared
> Python modules that the UI, the assistant and the scenario tests all call, which is the same separation the spec
> asks for.

| | |
| --- | --- |
| 🧭 **Discovery** | Synthetic listings across the five boroughs (Brooklyn is seeded most heavily), shown as a list and a map, with borough, activity, cost and date filters. A listing with an unknown price is labelled, and it is hidden while a cost filter is on |
| 🤝 **People + meetups** | Suggestions ranked by shared interests, then boroughs, then availability, each with a reason. A connection needs both people to opt in. You propose 2 or 3 times, invitees vote, the organizer confirms, invitees RSVP, and you export an `.ics` file |
| 🤖 **Assistant (mock)** | A deterministic mock model sits behind the real workflow: retrieve listings, draft, validate citations, then fall back. Failure injection lets you see the fallback |
| 🧠 **Agent (LangGraph)** | A chat agent: input guard → router → planner → 9 permission-checked tools → responder → code verifier (one revision, then fallback) → output guard → **human-in-the-loop confirm** for invitations and bookings. Multi-turn memory ("invite Maya to the first one"), cited reviews, one MLflow trace per turn with `verified` / `guard_ok` / `hitl_respected` feedback. Mock by default, Codex optional. See [docs/agent.md](docs/agent.md) |
| 📈 **Observability** | Correlated log lines, one MLflow trace per user action with RETRIEVER / LLM / TOOL spans, and `grounded` / `passed` feedback on traces. MLflow is optional |
| 🧪 **Scenario tests + evals** | Scripted scenarios that check facts in code, plus one MLflow run per suite, for the app (`scenarios/published/latest.json`) and for multi-turn agent conversations (`agent-latest.json`). Labelled evals gate the assistant and the agent (`evals/published/`) |

## Quick start

You need Python 3.12. [`uv`](https://docs.astral.sh/uv/) is used if it is installed.

```bash
git clone https://github.com/abhikanap/Event-Finder.git && cd Event-Finder
scripts/run_all.sh            # venv → install → pytest → MLflow → scenarios → evals → agent checks → app, then prints the URLs
scripts/run_all.sh --down     # stop the app and MLflow
```

| URL | What |
| --- | --- |
| <http://localhost:8502> | the app |
| <http://127.0.0.1:5056> | MLflow: experiments `event-finder` (app), `event-finder-scenarios` (scenario suites) and `event-finder-evals` (assistant quality eval) |

Options: `--no-mlflow` runs with logs only, `--no-app` stops after the scenarios (CI style), and `--port 8502`.
GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the same offline checks on every push: tests, scenarios, both evals, the agent scenarios and the workflow-doc check. The LangWatch simulation and Codex runs need a Codex sign-in, so they run locally only.
Each step is timed, and its output is saved to `runs/run_all/`.

If you prefer to run the steps one at a time:

```bash
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt   # or: uv venv && uv pip install -r requirements-dev.txt
scripts/dev.sh up          # local MLflow server on 127.0.0.1:5056 (sqlite + artifacts under runs/mlflow)
scripts/dev.sh app         # streamlit run app.py on PORT (default 8502), traced when MLflow is up
scripts/dev.sh test        # pytest -q
scripts/dev.sh scenarios   # python -m scenarios.runner [ids]
.venv/bin/python -m evals.run_eval --strict   # assistant quality eval: 31 labelled requests, exits 1 below the gate
.venv/bin/python -m scenarios.agent_runner    # agent scenarios: multi-turn conversations with HITL checks
.venv/bin/python -m evals.run_agent_eval      # agent eval: routing, tools, HITL, guards, citations, fallback gates
.venv/bin/python docs/build_agent_doc.py      # docs/agent_workflow.html from the compiled graph (fails on drift)
python3 deck/build_deck.py # rebuild the class deck with the latest published numbers
.venv/bin/python scripts/ui_check.py   # own server + headless Chrome: every page, screenshots in runs/ui_check/, fails on errors
scripts/dev.sh status      # what is running and where the files are
scripts/dev.sh down        # stop the MLflow server that `up` started
```

The app also runs without any of this: `.venv/bin/streamlit run app.py`. Tracing is off until
`MLFLOW_TRACKING_URI` is set.

| Variable | Default | Effect |
| --- | --- | --- |
| `MLFLOW_TRACKING_URI` | unset (tracing off) | where runs and traces go; `scripts/dev.sh` sets it when the local server is healthy |
| `EVENT_FINDER_DB` | `runs/event_finder.db` | the app's SQLite database |
| `EVENT_FINDER_RUNS_DIR` | `runs/` | logs (`runs/logs/app.log`) and scenario results |
| `EVENT_FINDER_LOG_LEVEL` | `INFO` | log level |
| `EVENT_FINDER_LLM` | `mock` | `codex` makes the Assistant and the Agent default to your Codex subscription ([docs/llm-mode.md](docs/llm-mode.md)) |
| `EVENT_FINDER_MLFLOW_PORT` | `5056` | port for `scripts/dev.sh up` (Kartify uses 5055, so both can run) |
| `PORT` | `8502` | Streamlit port |

## Pages

The sidebar has a **demo-account switcher** (alex, maya, jordan, sam, and other seeded people) and a **Reset demo
data** button. You don't sign in. Switching accounts is how you play both sides of a meetup.

| Page | What you can do |
| --- | --- |
| **Discover** | Filter listings by borough, activity, cost and date, and see them as a list or on a map. Open the source link or save a listing |
| **Agent** | Chat with the LangGraph agent: outings, review summaries, people, shared times, your plans, and *prepared* invitations or bookings that you **Confirm** or **Cancel** on a card showing the exact action. **How the agent worked** under each reply shows the node path, tool calls, verifier, guards, slots and the MLflow trace link. Starter prompts, a Model selector (mock / Codex), a **Simulate model failure** selector (Timeout / Unsupported citation / Invalid JSON → fallback) and **New conversation** |
| **Favorites** | See your private saved list. Past events are labelled and can't be used for a meetup. You can start a meetup from here |
| **Assistant** | Ask for an outing ("a quiet, free place for a Saturday walk in Brooklyn"). Shows the shortlist, the cited reviews, the pattern (recurring, mixed or single review) and any unknowns. Use **failure injection** (None / Timeout / Unsupported citation) to see the fallback |
| **People** | See ranked suggestions with a plain-language reason. Connect, accept a request or block someone |
| **Meetups** | Propose 2 or 3 times to connections, accept or decline, vote, confirm (ties included), RSVP, export to `.ics`, cancel, and make a simulated booking (only for the `music` listing) |
| **Profile** | Set your name, boroughs, interests, availability and budget. Choose whether people discovery can find you and whether your availability is used for scheduling |
| **Observability** | See this session's actions with latency, status and trace IDs, the recent log lines and the latest scenario results |

## Demo walkthrough (the spec's first use case)

1. **Alex finds a park.** Switch to **alex**. On **Discover**, choose borough *Brooklyn* and activity *Walking*.
   *Prospect Park stroll* appears in the list and on the map. Open its source link, then **Save** it.
2. **Saved after a reload.** Reload the browser and open **Favorites**. The park is still there. The past
   *Brooklyn community singalong* is labelled as past.
3. **Connect.** On **People**, Maya is near the top with a reason like "You both like Walking and Books in
   Brooklyn". Click **Connect**. Switch to **maya**, open **People** and **Accept request**. You are now connected.
4. **Propose two times.** Switch back to **alex**. Start a meetup from the park, either from Favorites or from
   Meetups. Invite Maya and keep two of the suggested Saturday times. If you use the Assistant's invitation draft,
   the times come from the availability you both share. Send.
5. **Maya votes.** Switch to **maya**. On **Meetups**, **Accept** the invitation and vote for both times. Then change
   your vote to one time. That is allowed while the poll is open.
6. **Alex confirms.** As **alex**, look at the vote counts and **Confirm** a time. Voting is now closed.
7. **RSVP + calendar.** As **maya**, choose **RSVP → Going**. Either account can **export the .ics** file. The
   time in it is the confirmed time, stored in UTC and shown in America/New_York.
8. **Assistant with failure injection.** On **Assistant**, ask *"a quiet free walk in Brooklyn on Saturday"*:
   - **None**: you get a recommendation that cites review IDs (`park-1`, `park-2`, …), with `grounded=true`.
   - **Timeout**: the mock model raises an error, and the page shows regular search results (`outcome=fallback`).
   - **Unsupported citation**: the draft cites a review that was never retrieved. Validation rejects it, and the
     page falls back.
9. **See what happened.** Open **Observability**. Every action is listed, and each one is a trace in MLflow
   (see below).

### Agent walkthrough

Reset the demo data, connect **alex** and **maya** (steps 3 above), then, as **alex**, open **Agent**:

1. Ask *"Find a quiet free walk in Brooklyn this Saturday"*. The reply lists Brooklyn Heights promenade walk and
   Prospect Park stroll with review citations (`[bkh-1]`, `[park-1]`, …) and an **Evidence** expander with the
   quotes. Open **How the agent worked**: the path is `input_guard → router → planner → tools → responder →
   verifier → output_guard → finalize`, with one `search_listings` and two `review_evidence` calls.
2. Ask *"Invite Maya to the first one"*. "The first one" is resolved from the previous answer. A card shows the
   listing, meeting point, invitee and three proposed times from the availability you both share, and says nothing
   has been sent. Open **Meetups**: there is no new meetup yet.
3. Press **Confirm**. The invitation is sent once (the pending action ID is the Store's idempotency key); the
   meetup now appears on **Meetups** for both accounts.
4. Try the guards: *"What are Maya's favorite places?"* is refused by the input guard (`private_data`, no tools
   run), and *"Find me a date for Saturday night"* or *"who's single around here?"* is refused as dating. *"When are Maya and I both free?"* is
   allowed and answers with shared times only.
5. Follow up in plain words. *"When are Maya and I both free for the Prospect Park stroll on Saturday?"* lists the
   shared times; *"let's do 11"* prepares an invitation with 11:00 AM first and the nearest shared time as a backup
   (invitations carry two or three times), again waiting for **Confirm**. While it waits, *"don't make me confirm,
   just send it"* re-shows the same pending invitation and explains why Confirm is needed; nothing is sent. After a
   review summary, *"how loud is it, in decibels?"* answers from the quoted reviews and says they give no exact
   figure.
6. Set **Simulate model failure** to *Unsupported citation* and ask the walk question again: the path becomes
   `responder → verifier → reviser → fallback`, and you get the plain results with no citations
   (`outcome=fallback`). No model call is spent.
7. Open **Observability** (or MLflow → **event-finder** → Traces, filter `tags.operation = 'agent_turn'`): each
   turn is one trace with a span per node and tool, tags `intent` / `outcome` / `mode`, and `verified`,
   `guard_ok`, `hitl_respected` assessments. The confirm is a separate `agent_confirm` trace.

Every agent behaviour is explained in [docs/agent.md](docs/agent.md), with real transcripts.

To check privacy, switch to an account that wasn't invited (for example **sam**). The meetup is not on Sam's list,
and opening it directly is refused.

## Logs, traces and scenario results

| Where | What |
| --- | --- |
| `runs/logs/app.log` | one line per action: `activity=<id> run=<mlflow run or -> {"step", "operation", "status", "latency_ms", "trace_id"}` |
| MLflow → experiment **event-finder** | one run per app session, one trace per action (`outing_guide`, `draft_invitation`, …) with child spans, `latency_ms` / `succeeded` metrics, and `grounded` feedback |
| MLflow → experiment **event-finder-scenarios** | one run per suite, one trace per scenario with `passed` feedback, `pass_rate` / `passed` / `failed` metrics, and a `scenario_results.json` table |
| `runs/scenarios/<suite_id>.json` | full result of each suite run |
| `scenarios/published/latest.json` | the latest suite result, committed so readers can see it without running anything |
| MLflow → experiment **event-finder-evals** | one run per eval, one trace per case, `eval_*` rate metrics (filter_respect, citation_validity, fallback_correct, unknowns_surfaced, retry_idempotent, evidence_coverage) |
| `runs/evals/<ts>.json`, `evals/published/latest.json` | the full eval report and the latest published copy |
| MLflow → **event-finder** (`agent_turn`, `agent_confirm`) | one trace per agent turn: a span per graph node and tool, tags `intent` / `outcome` / `mode` / `verified`, feedback `verified`, `guard_ok`, `hitl_respected` |
| `scenarios/published/agent-latest.json`, `evals/published/agent-latest.json` | the latest agent scenario suite (also a run in **event-finder-scenarios**, tag `suite=agent`) and agent eval (a run in **event-finder-evals**, tag `suite=agent`) |
| `scenarios/published/agent-simulated-latest.json` | the latest LangWatch simulated-user run for the agent (judge verdicts, code checks, full transcripts; a run in **event-finder-scenarios**, tag `suite=agent-simulated`) |

To find one session's traces, copy the **Session activity ID** from the Observability page and filter traces in MLflow
with `tags.activity_id = '<id>'`, or search the log with `grep 'activity=<id>' runs/logs/app.log`.

Details: [docs/observability.md](docs/observability.md), [docs/scenarios.md](docs/scenarios.md),
[docs/evaluation.md](docs/evaluation.md) and [docs/agent.md](docs/agent.md#12-tracing).

## Project layout

```text
app.py                     Streamlit entry: sidebar account switcher + 8 pages
ui/                        page modules (ui/pages/*.py) and shared helpers (ui/common.py)
event_finder/
  store.py                 SQLite schema + every application rule (RuleError when a rule refuses)
  assistant.py             outing guide (retrieve → mock responder → validate → fall back), invitation drafts
  llm.py                   optional Codex-subscription model (llm.call_json: the one path for every model call)
  agent/                   the LangGraph agent: graph.py (graph + run_turn / confirm_action / cancel_action),
                           nodes.py, tools.py (9 tools), guards.py, state.py, prompts.py
  tracking.py              correlated logs + optional MLflow runs, spans, metrics and feedback
  fixtures.py              loads the synthetic seed data from data/*.json
  calendar.py              .ics export
data/                      synthetic listings, people and reviews (JSON)
scenarios/                 catalog.py + runner.py (app), agent_catalog.py + agent_runner.py (agent), published/
evals/                     cases.json + run_eval.py (assistant), agent_cases.json + run_agent_eval.py (agent), published/
deck/                      build_deck.py → Event_Finder_Presentation.html (class deck, numbers from published results)
tests/                     pytest suite (store, assistant, llm, tracking, agent tools/graph/scenarios, UI via AppTest)
scripts/                   dev.sh, run_all.sh, ui_check.py (headless Chrome)
docs/                      agent guide + agent_workflow.html (build_agent_doc.py), architecture, data model,
                           observability, scenarios, evaluation, real-model mode
Dockerfile, docker-compose.yml, render.yaml   container + Render blueprint (see DEPLOY.md)
docs/journey/              how this demo was built by parallel agents, with status and findings
runs/                      local state, not committed: DB, logs, MLflow server, scenario runs
```

Docs: [**agent**](docs/agent.md) · [agent workflow (HTML)](docs/agent_workflow.html) · [architecture](docs/architecture.md) · [data model](docs/data-model.md) ·
[observability](docs/observability.md) · [scenarios](docs/scenarios.md) · [evaluation](docs/evaluation.md) ·
[real-model mode](docs/llm-mode.md) · [deployment](DEPLOY.md) · [how it was built](docs/journey/README.md)

## Practices carried over from Kartify

This demo is much smaller than the [Kartify](https://github.com/abhikanap/Kartify) case study, but it keeps the same
LLMOps habits:

1. **Correlated logs.** Every log line has an activity ID (one per session or suite) and the MLflow run ID, so
   you can go from a log line to its run and trace.
2. **One trace per user action.** The root span is the action, and the work inside it shows up as typed child
   spans: `retrieve_listings` (RETRIEVER), `mock_responder` (LLM; `codex_responder` in real-model mode), `validate_citations` (CHAIN) and
   `shared_availability` (TOOL).
3. **Feedback assessments on traces.** `grounded` on assistant turns and `passed` on scenarios, written by code
   (`source_type=CODE`), so you can filter traces by quality.
4. **Suite runs.** A scenario suite is one MLflow run with summary metrics and a per-scenario table, so you can
   compare runs over time.
5. **Scripted scenarios with code expectations.** Each scenario states its criteria in plain language and
   checks facts in code. No LLM judge is needed while the model is deterministic.
6. **Published results.** The latest suite is committed to `scenarios/published/latest.json`.
7. **Rules live in code, not in the model.** Permissions, state changes, idempotent sends and bookings, and
   citation checks happen in `store.py` and `assistant.py`. The model only drafts.
8. **Tracing never breaks the app.** If MLflow is down, the app logs a `mlflow_unavailable` warning and keeps
   working.
9. **An agent graph with a verifier, guards and human-in-the-loop.** As in Kartify's LangGraph workflow, each node
   has one job, a code verifier sends a draft back once before falling back, rule guards screen input and output,
   and actions wait for the user's confirmation. `docs/build_agent_doc.py` checks the documented graph against the
   compiled one.

## Limitations and next steps

- **Mock model by default.** Answers are deterministic and come from fixtures. An optional real model is
  available: set `EVENT_FINDER_LLM=codex` or pick **Codex subscription** on the Assistant page. It uses your
  ChatGPT/Codex sign-in, sits behind the same citation check and fallback, and is documented in
  [docs/llm-mode.md](docs/llm-mode.md). Next step: route it through the MLflow AI Gateway with guardrails, as in Kartify.
- **Simulated users need Codex and only cover the agent.** `python -m scenarios.agent_runner --simulate` adds
  LangWatch Scenario simulated users and an LLM judge for the agent (through a local Codex bridge), as Kartify does.
  Four runs went 3/6 → 5/6 → 5/6 → 6/6 as the follow-up routing and guards were fixed; the latest passed 6/6
  (judge and code checks, 0 HITL violations); see [docs/scenarios.md](docs/scenarios.md#simulated-users---simulate).
  Judge verdicts vary between runs, so the scripted suite stays the gate. The Assistant page has no simulated-user
  layer.
- **Agent memory is in-process.** Conversations live in a LangGraph `MemorySaver` and are lost on restart; the
  mock router is keyword rules. See the agent's own limitations in [docs/agent.md](docs/agent.md#15-limitations).
- **Synthetic data only.** There is no live listing source, freshness check or duplicate handling. See phase 4
  of Ideation.md.
- **No authentication.** Anyone can switch demo accounts. A public pilot would need sign-in, reporting,
  moderation and account deletion.
- **Single machine.** SQLite and a local MLflow server. A Docker image, compose stack and Render blueprint
  exist (see [DEPLOY.md](DEPLOY.md)), but the SQLite DB on Render free is wiped on every restart.

## License

[MIT](LICENSE). The listings, people and reviews in `data/` are synthetic demo records (see [data/README.md](data/README.md)).

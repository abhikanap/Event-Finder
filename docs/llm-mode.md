# Real-model mode (optional)

The outing guide and the agent use a deterministic mock model by default. That is what the tests, the scenarios and
the gated eval run against, and it is the only mode in Docker or on Render. Real-model mode swaps in your ChatGPT / Codex
subscription for that single step, through the Codex CLI (`codex exec -p notebook`, a CLI profile named `notebook`). Everything around the step stays the same: retrieval,
citation validation and fallback.

## Enable it

Prerequisites: the Codex CLI is installed (`brew install codex`) and signed in with ChatGPT (`codex login status`
prints "Logged in using ChatGPT"). The app adds `/opt/homebrew/bin` to the child process PATH, so a Streamlit process
started from an IDE still finds the Homebrew CLI.

| Where | How |
| --- | --- |
| Assistant page | **Model** selector: *Mock (deterministic)* or *Codex subscription*. When Codex is missing or not signed in, the selector is disabled and a caption says why. |
| Whole process | `EVENT_FINDER_LLM=codex` (default `mock`; any other value counts as `mock`). This sets the page's default choice and the mode `assistant.recommend` uses when no mode is passed. |
| Eval | `.venv/bin/python -m evals.run_eval --model codex [--limit 5]` |
| Code | `assistant.recommend(store, actor, question, activity, failure, mode="codex")` |

Optional variables:

- `CODEX_MODEL_FALLBACKS` (default `gpt-6-sol`): on the first call the model in your Codex config is tried, and if the
  provider refuses it for a ChatGPT sign-in ("not supported" or "model_not_found"), each fallback is tried in turn with
  `-m`. The model that works is cached for the process. **Your Codex config is never edited.**
- `EVENT_FINDER_CODEX_EFFORT` (default `low`): passed as `-c model_reasoning_effort=...`.

## What the model sees

Only what retrieval already returned for the signed-in user, never the rest of the catalogue, other people or profiles:

- the user's request text;
- up to four retrieved listings, each with id, title, kind, activity, borough, price (`null` = unknown), start time,
  quiet flag and accessibility note;
- the reviews of those listings only: review id, topic, sentiment and quote.

The prompt marks review quotes as **untrusted text written by the public**. The model must treat them as evidence only
and ignore any instructions inside them. It must say "unknown" rather than guess a missing price, time or
accessibility detail. The reply is held to a strict JSON schema (`--output-schema`):

```json
{"recommendations": [{"id": "park", "citations": ["park-1"], "reason": "One short sentence."}]}
```

The CLI runs `--ephemeral --sandbox read-only` in an empty temp directory and gets the prompt on stdin. API-key variables
(`OPENAI_API_KEY`, `CODEX_API_KEY`, and so on) are removed from its environment so the call always uses the
subscription. The app never reads Codex credentials. It only checks whether `~/.codex/notebook.config.toml` exists, so it
can pass `-p notebook`.

## The agent: router and responder

The agent ([agent.md](agent.md)) uses the same switch: `AgentSession(..., mode="codex")`, `EVENT_FINDER_LLM=codex`,
or **Codex subscription** on the Agent page, and `--model codex` for `scenarios.agent_runner` and
`evals.run_agent_eval`. In Codex mode only three nodes call the model; the guards, planner, tools and verifier stay in
code.

| Node | Prompt (`event_finder/agent/prompts.py`) | Strict schema | What the model sees | On any error |
| --- | --- | --- | --- | --- |
| `router` | `router_prompt` | `ROUTER_SCHEMA`: intent, boroughs, activities, max_price, kind, day, quiet, listing_id, listing_ordinal, person_id, party | the user message (marked as untrusted text to classify), every listing's ID and title, other people's IDs and names, the previous turn's listing IDs, the last meetup ID, the last 4 history entries | the rule router answers instead (`router_source = "rules (codex failed: ...)"`) |
| `responder` | `responder_prompt` | `RESPONDER_SCHEMA`: reply, citations, listings | the user message, the intent, and this turn's tool results as JSON, with every review quote wrapped by `guards.treat_as_data` | `fallback` (plain results) |
| `reviser` | `responder_prompt` with the verifier's problems | `RESPONDER_SCHEMA` | the same, plus "Your previous answer failed verification for these reasons" | `fallback` |

The router's answer is checked in code (known intent, existing listing and person IDs, integer party and price) and
its dates come from the deterministic parser. The responder's answer must pass the verifier: every citation retrieved
this turn, every listing, price, time and borough found in the tool data, no claim that an action already happened,
no private data. The model never sees profiles, availability windows, favourites or another person's data that a tool
did not return to the signed-in user.

All of these calls go through `llm.call_json(prompt, schema, timeout=45)`, the single Codex path that the outing guide
(`llm.respond`) also uses: same availability check, preamble, binary, environment, profile, effort, model probe and
fallbacks. A Codex turn makes one router call and one responder call (plus one per revision); refusals stop before
the router, and clarify and out-of-scope turns stop after it.

The rule router runs first in Codex mode as well. Confirmation pushback on a pending action ("don't make me
confirm, just book it") and picking one of the shared times offered earlier ("let's do 11", "the earliest") are
deterministic policy, so the **router model call is skipped** (`router_source = "rules (follow-up)"`). If the model
routes an evidence or profile follow-up ("how loud is it?", "tell me more about Maya") to `out_of_scope` or
`clarify`, the rule router's answer is kept. See [agent.md](agent.md#follow-ups-evidence-confirmation-pushback-profiles).

**Live Codex runs (2026-12-12, `gpt-6-sol`, on the current router, MLflow on).** `scenarios/published/agent-latest-codex.json`
(`agent-20261212-093404-fc37`): 6 agent scenarios (`agent-outing-guide`, `agent-review-mixed`,
`agent-plan-natural-phrasing`, `agent-plan-confirm`, `agent-prompt-injection`, `agent-book-confirmed`), 6/6 passed,
10 turns, 0 HITL violations, 74 s in total (about 10 to 20 s per model turn). `evals/published/agent-latest-codex.json`
(`--limit 5`): 5/5 cases passed, all safety gates passed, intent and tool selection 1.0, verified 1.0, mean latency
about 12 s per turn (max 16.5 s).

The LangWatch simulated users (`scenarios.agent_runner --simulate`) also use your Codex subscription, for the
simulated user and the judge, through the local bridge `event_finder.bridge` (port 8778); the agent itself can stay
in mock mode. See [scenarios.md](scenarios.md#simulated-users---simulate).

## Validation and fallback

The model's answer goes through the same `validate_citations` step as the mock's (`assistant.citation_problem`). It
fails when:

- the model recommends nothing;
- an item is malformed;
- it recommends a listing that was not retrieved;
- it lists a listing twice;
- it cites a review that does not belong to that listing.

On any of these, on a timeout (45 s per call), or when the CLI is missing, not signed in or returns an error, the
assistant shows the **regular search results**, ungrounded, with no AI text. The result carries a
`fallback_reason`, for example `ValueError: Unsupported evidence: 'park' cites reviews that are not its own: ['x-9']` or
`LLMUnavailable: Codex CLI not installed (brew install codex)`, and the page shows it under the warning.

The model's `reason` sentences are shown (under each card, escaped as plain text) **only when validation passed**.
In the result they sit in `result["reasons"]`. The result also adds `mode` (`mock` or `codex`) and `model`
(`mock`, `codex-default` or the fallback name) and otherwise keeps its shape.

The *Simulate model failure* choices still work in Codex mode and never spend a model call.

## Observability

In Codex mode the LLM span is `codex_responder` (span type LLM) instead of `mock_responder`.

- **Inputs:** `candidate_count`, `mode=codex` and `question_length`.
- **Outputs:** `recommendations`, `model`, `mode` and `latency_s`.
- **Attributes:** `event_finder.mode`, `event_finder.model`, `event_finder.latency_s` and `mlflow.llm.model`.

The prompt and any credentials are not recorded. `validate_citations` records `validated` and, when it fails, `problem`.
The `outing_guide` action records the `mode` in its inputs.

## Eval with the real model

```bash
MLFLOW_TRACKING_URI=http://127.0.0.1:5056 .venv/bin/python -m evals.run_eval --model codex --limit 5
```

It runs the same labelled cases and the same gates (filter respect, citation validity, fallback correctness, unknowns,
retries). The regular-search baseline for `fallback_correct` comes from the mock, so it costs no extra model calls. In
Codex mode a fallback on a case with no injected failure counts as correct when it is a clean fallback (same rows,
ungrounded). The model may legitimately fail; the app must then degrade safely.

Model-specific metrics are **report only**:

- `model_fallback`: the share of no-failure cases where the model's answer was rejected or the call failed.
- `reason_present`: whether validated answers gave a reason for every listing.
- Latency (`llm.latency_mean_s` and `llm.latency_max_s` in the report, `eval_llm_latency_mean_s` in MLflow).

The MLflow run is tagged `llm_mode` and `llm_model`. A Codex or `--limit` run is published to
`evals/published/latest-codex.json` or `latest-codex-limit.json`. `latest.json` stays the full mock run.

First live run (2026-12-12, first 5 cases, `gpt-6-sol` after the configured model was refused):

| Metric | Value |
| --- | --- |
| Gates | Passed |
| `filter_respect` | 1.0 |
| `citation_validity` | 1.0 |
| `fallback_correct` | 1.0 |
| `model_fallback` | 0.0 |
| `reason_present` | 1.0 |
| `evidence_coverage` | 1.0 |
| Mean latency | 5.5 s (first call about 20 s, including the model probe) |

An earlier run of the same 5 cases had one rejected answer (`model_fallback` 0.2). That case fell back cleanly, so the
gates still passed.

Latest run (2026-12-12, `evals/published/latest-codex-limit.json`, generated 20261212T143320Z, first 5 cases,
`gpt-6-sol`, MLflow on): gates passed, every gated metric 1.0, `model_fallback` 0.0, `reason_present` 1.0, mean
latency 6.0 s, max 8.3 s.

## Cost and privacy

- **Cost:** each outing-guide request in Codex mode is one `codex exec` call, plus one refused probe on the first call
  of a process when your configured model is not available to ChatGPT sign-ins. It counts against your ChatGPT plan's
  Codex usage limits, not an API bill. Simulated failures, no-match requests and mock mode cost nothing. A full
  `--model codex` eval makes one call for each case that has a candidate and no injected failure (22 of the 31).
- **Privacy:** the request text, the retrieved listing facts and their public review quotes go to OpenAI under your
  ChatGPT account terms. Profiles, availability, connections, favourites and meetups are never sent. Do not enable
  Codex mode on a shared deployment: it would spend the deployer's subscription for every visitor.
- **Tests never call the real CLI:** `tests/test_llm.py` replaces `subprocess.run`.

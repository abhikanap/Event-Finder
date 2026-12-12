# Assistant quality eval

Labelled outing requests run through the real `assistant.recommend` workflow (parse, retrieve,
mock model, validate citations, fall back). Each returned listing is checked against what the
request *should* mean, written down by hand in `cases.json`, not against what the parser produced.

## Run

```bash
.venv/bin/python -m evals.run_eval            # table + rates, gate on core cases
.venv/bin/python -m evals.run_eval --strict   # gate on probe cases too
.venv/bin/python -m evals.run_eval --json     # report JSON only
MLFLOW_TRACKING_URI=http://127.0.0.1:5000 .venv/bin/python -m evals.run_eval   # also log to MLflow
.venv/bin/python -m evals.run_eval --model codex --limit 5   # real model via your Codex subscription (optional)
```

`--model codex` sends the same cases through your ChatGPT/Codex subscription instead of the mock; gates are unchanged,
`model_fallback`, `reason_present` and latency are report-only, and the report goes to `published/latest-codex*.json`
(`latest.json` stays the full mock run). See [docs/llm-mode.md](../docs/llm-mode.md).

Each run uses a fresh temporary SQLite store and a fixed clock (`now` in `cases.json`: Wednesday
9 Dec 2026, 10:00 New York), so results do not depend on the day you run it. Output:

- `runs/evals/<timestamp>.json` holds the full report for that run (every case, parsed filters, violations, citations).
- `evals/published/latest.json` is a copy of the most recent report, ready to show.
- MLflow (only when `MLFLOW_TRACKING_URI` is set) gets one run in the `event-finder-evals` experiment,
  a trace for every case, `eval_*` and `eval_core_*` metrics, and `eval_report.json` as an artifact.
  With no tracking URI it runs fully offline.

The command exits with 1 when a gated rate is below its threshold.

## Cases (`cases.json`)

31 requests from six seeded people: 20 core requests, 5 with an injected model failure and 6 phrasing probes.
The labelled constraints are boroughs (`null` means the person's profile boroughs), activities,
max_price, kind, date (`saturday`, `sunday`, `weekend`) and quiet, plus the expected outcome.
Coverage:

- Review evidence: recurring (park, promenade), mixed (café, market, jazz set, night market),
  single-review and no-review (sparse) listings.
- Unknown prices: requests with a budget where the only candidate has no price (expected `no_matches`),
  and one without a budget where an unknown price is allowed.
- Archived events: the `past` and `queens-past-gig` listings must never come back.
- No match: a request nothing in the catalogue satisfies.
- Model failures: `Timeout`, and `Unsupported citation` on a well-reviewed listing and on one with
  no reviews. One case injects a failure where nothing is retrieved, so the model is never called.
- Probes (`set: probe`): everyday phrasing that first exposed parser gaps: "jazz" (Music), "less than $10"
  (read as at most $10), "dumplings" (Food). Three later probes cover "cheap" (at most $15, `CHEAP_MAX_PRICE`),
  "$N or less" with "hike", and "poetry". Two of those three expect a match that has no reviews, which checks
  that evidence is reported honestly. Probes are reported every run and gated only with `--strict`; all 6
  passed after the parser fixes (agent I, 2026-12-12).

## Metrics

| Metric | Per case | Gate |
| --- | --- | --- |
| `filter_respect` | Every returned listing matches the labelled borough, activity, price (unknown fails), kind, date, quiet, and is not a past event | 1.0 |
| `citation_validity` | When the outcome is `recommended`, the model cites every returned listing and only reviews of that listing | 1.0 |
| `fallback_correct` | With an injected failure and candidates, the outcome is `fallback`, ungrounded, with the same rows as regular search. Without a failure it never falls back. With no candidates, `no_matches` | 1.0 |
| `unknowns_surfaced` | When a cost filter is active, no listing with an unknown price is returned | 1.0 |
| `retry_idempotent` | Repeating `create_meetup` with the same action id, and repeating `book`, does not create a second meetup or booking | 1.0 |
| `outcome_match` | Outcome equals the labelled outcome | report only |
| `parse_match` | Parsed filters equal the labelled constraints (explains `filter_respect` failures) | report only |
| `evidence_coverage` | Share of recommended listings that have at least one citation (sparse evidence) | report only |
| `assistant_quality` | `filter_respect` and `citation_validity` and `fallback_correct` all hold | headline |

## How this maps to the Ideation success measure

> Assistant quality: share of evaluated recommendations that respect filters and cite supporting
> evidence. Include mixed and sparse reviews, model failures, and retries of confirmed actions.

- "Respect filters" is `filter_respect` together with `unknowns_surfaced`.
- "Cite supporting evidence" is `citation_validity`, with `evidence_coverage` showing how much of the shortlist has any evidence.
- "Mixed and sparse reviews" are covered by the cases tagged `evidence: mixed|single|none`.
- "Model failures" are the `fail-*` cases, scored by `fallback_correct`.
- "Retries of confirmed actions" is `retry_idempotent`.
- `assistant_quality` is the headline share.

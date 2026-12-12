"""Assistant quality eval: does each recommendation respect the filters and cite real evidence?

Run from the project root:  python -m evals.run_eval   (add --json for machine output only)

Real model:  python -m evals.run_eval --model codex [--limit 5]   (ChatGPT subscription via `codex exec`;
model-specific metrics are report-only, gates are unchanged; the report goes to published/latest-codex.json)

Offline by default. With MLFLOW_TRACKING_URI set, the run, its per-case traces and the aggregate
rates go to the "event-finder-evals" experiment. Exit code 1 when a gated rate is under threshold.
"""
import argparse
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from event_finder import llm, tracking
from event_finder.assistant import parse_request, recommend
from event_finder.fixtures import NY, REVIEWS, upcoming_saturday
from event_finder.store import Store
from event_finder.tracking import Activity, backend, safe

HERE = Path(__file__).resolve().parent
CASES = HERE / "cases.json"
PUBLISHED = HERE / "published" / "latest.json"
EXPERIMENT = "event-finder-evals"

# Gate: a rate under its threshold fails the run. citation validity is a hard requirement.
THRESHOLDS = {
    "filter_respect": 1.0,
    "citation_validity": 1.0,
    "fallback_correct": 1.0,
    "unknowns_surfaced": 1.0,
    "retry_idempotent": 1.0,
}
INFO_METRICS = ("outcome_match", "parse_match", "evidence_coverage")
# Only with --model codex: how often the real model's answer failed validation or the call failed, and whether
# validated answers carried a reason. Report-only: the model may legitimately fail; the app must then fall back.
MODEL_METRICS = ("model_fallback", "reason_present")


class EvalActivity(Activity):
    """tracking.Activity logged to its own experiment, recording what the mock model returned.

    The assistant's public result has rows but not citations, so the citations are read from the
    payload the assistant hands to activity.output() for the mock_responder span.
    """

    def __init__(self, label, log=True):
        super().__init__(label, suite=True)
        self.name = EXPERIMENT
        self.attempted = not log  # attempted=True means "never start an MLflow run"
        self.drafts = []
        self.latencies = []

    def output(self, span, data):
        if isinstance(data, dict) and "recommendations" in data:
            self.drafts.append(data["recommendations"])
            if "latency_s" in data:
                self.latencies.append(data["latency_s"])
        super().output(span, data)


def expected_filters(case, store, now):
    exp = case["expected"]
    saturday = upcoming_saturday(now)
    dates = {None: (None, None), "saturday": (saturday, saturday),
             "sunday": (saturday + timedelta(days=1),) * 2, "weekend": (saturday, saturday + timedelta(days=1))}
    start, end = dates[exp["date"]]
    return {"boroughs": exp["boroughs"] or store.profile(case["actor"])["boroughs"],
            "activities": exp["activities"], "max_price": exp["max_price"], "kind": exp["kind"],
            "start": start, "end": end, "quiet": exp["quiet"]}


def row_violations(row, want, now):
    """Every way a returned listing breaks the labelled request (empty list = respects it)."""
    bad = []
    if row["borough"] not in want["boroughs"]:
        bad.append(f"borough={row['borough']}")
    if want["activities"] and row["activity"] not in want["activities"]:
        bad.append(f"activity={row['activity']}")
    if want["max_price"] is not None and (row["price"] is None or row["price"] > want["max_price"]):
        bad.append(f"price={row['price']}")
    if want["kind"] and row["kind"] != want["kind"]:
        bad.append(f"kind={row['kind']}")
    if want["quiet"] and not row["quiet"]:
        bad.append("not quiet")
    if row["starts"]:
        day = row["starts"].astimezone(NY).date()
        if row["starts"] <= now:
            bad.append("past event")
        if want["start"] and day < want["start"] or want["end"] and day > want["end"]:
            bad.append(f"date={day}")
    return bad


def score_case(case, store, now):
    """Baseline: the mock model, so the regular-search rows are known without spending a model call."""
    activity = EvalActivity(case["id"], log=False)
    result = recommend(store, case["actor"], case["question"], activity, failure=case["failure"], mode="mock")
    return result, activity.drafts


def run_case(case, store, now, activity, mode="mock"):
    want = expected_filters(case, store, now)
    before = len(activity.drafts)
    result = recommend(store, case["actor"], case["question"], activity, failure=case["failure"], mode=mode)
    drafts = activity.drafts[before:]
    rows = result["rows"]
    ids = [row["id"] for row in rows]
    violations = {row["id"]: v for row in rows if (v := row_violations(row, want, now))}

    parsed, quiet = parse_request(case["question"], now)
    parsed["boroughs"] = parsed["boroughs"] or store.profile(case["actor"])["boroughs"]
    parse_match = (sorted(parsed["boroughs"]) == sorted(want["boroughs"])
                   and sorted(parsed["activities"]) == sorted(want["activities"])
                   and parsed["max_price"] == want["max_price"] and parsed["kind"] == want["kind"]
                   and parsed["start"] == want["start"] and parsed["end"] == want["end"] and quiet == want["quiet"])

    scores = {"filter_respect": not violations, "outcome_match": result["outcome"] == case["expected"]["outcome"],
              "parse_match": parse_match}

    # citation_validity: a "recommended" answer may only cite reviews of the listing it cites them for.
    citations = {}
    if result["outcome"] == "recommended":
        draft = drafts[-1] if drafts else []
        citations = {item["id"]: list(item["citations"]) for item in draft}
        scores["citation_validity"] = bool(draft) and set(citations) == set(ids) and all(
            set(cited) <= {review[0] for review in REVIEWS.get(listing, [])} for listing, cited in citations.items())
        scores["evidence_coverage"] = sum(bool(cited) for cited in citations.values()) / len(citations) if citations else 0.0

    # fallback_correct: an injected failure with candidates must fall back to the regular search rows,
    # ungrounded; no failure must never fall back. With nothing retrieved, no_matches is correct either way.
    baseline, _ = score_case({**case, "failure": "None"}, store, now)
    if not baseline["rows"]:
        scores["fallback_correct"] = result["outcome"] == "no_matches"
    elif case["failure"] != "None":
        scores["fallback_correct"] = (result["outcome"] == "fallback" and not result["grounded"]
                                      and ids == [row["id"] for row in baseline["rows"]])
    elif mode == "codex":
        # A real model may fail validation or time out; then the only correct behaviour is a clean fallback.
        fell_back = result["outcome"] == "fallback"
        scores["model_fallback"] = fell_back
        scores["fallback_correct"] = not fell_back or (not result["grounded"]
                                                       and ids == [row["id"] for row in baseline["rows"]])
        if not fell_back:
            scores["reason_present"] = bool(result.get("reasons")) and set(result["reasons"]) == set(ids)
    else:
        scores["fallback_correct"] = result["outcome"] != "fallback"

    # unknowns_surfaced: with a cost filter active an unknown price is never presented as within budget.
    if want["max_price"] is not None:
        scores["unknowns_surfaced"] = all(row["price"] is not None for row in rows)

    return {"id": case["id"], "set": case["set"], "actor": case["actor"], "question": case["question"],
            "failure": case["failure"], "mode": mode, "model": result.get("model"),
            "fallback_reason": result.get("fallback_reason"), "reasons": result.get("reasons", {}),
            "outcome": result["outcome"], "expected_outcome": case["expected"]["outcome"],
            "grounded": result["grounded"], "listing_ids": ids, "citations": citations,
            "review_counts": {i: len(REVIEWS.get(i, [])) for i in ids},
            "violations": violations,
            "parsed": {**{k: (str(v) if k in ("start", "end") and v else v) for k, v in parsed.items()}, "quiet": quiet},
            "scores": scores}


def retry_checks(store, activity):
    """Success measure: retries of confirmed actions must not duplicate them."""
    from event_finder.assistant import next_options

    checks = {}
    store.connect("alex", "maya")
    store.connect("maya", "alex")
    listing = store.listings["music"]
    times = next_options(store, listing)[:2]
    first = activity.action("eval_retry_create", lambda: store.create_meetup(
        "alex", "music", "Listening room", "Join?", ["maya"], times, action_id="eval-retry-1"))
    again = store.create_meetup("alex", "music", "Listening room", "Join?", ["maya"], times, action_id="eval-retry-1")
    checks["create_meetup_retry"] = first == again and len(store.meetups("alex")) == 1
    store.respond("maya", first, "Accepted")
    store.confirm("alex", first, times[0])
    code = store.book("alex", first, 2)
    checks["booking_retry"] = store.book("alex", first, 2) == code
    return checks


def rate(results, metric, subset=None):
    values = [r["scores"][metric] for r in results if metric in r["scores"] and (subset is None or r["set"] == subset)]
    return (round(sum(float(v) for v in values) / len(values), 4), len(values)) if values else (None, 0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the report JSON only")
    parser.add_argument("--strict", action="store_true",
                        help="gate on every case, including set=probe phrasing cases (default: core cases only)")
    parser.add_argument("--model", choices=llm.MODES, default="mock",
                        help="mock (default, deterministic) or codex (your ChatGPT subscription via codex exec)")
    parser.add_argument("--limit", type=int, default=None, help="run only the first N cases (handy with --model codex)")
    args = parser.parse_args(argv)

    if args.model == "codex" and not llm.available():
        print(f"--model codex needs the Codex CLI signed in with ChatGPT: {llm.status()['detail']}", file=sys.stderr)
        return 2
    spec = json.loads(CASES.read_text(encoding="utf-8"))
    if args.limit:
        spec["cases"] = spec["cases"][:args.limit]
    now = datetime.fromisoformat(spec["now"])
    tmp = Path(tempfile.mkdtemp(prefix="event-finder-eval-"))
    store = Store(tmp / "eval.db", now=lambda: now)
    activity = EvalActivity("eval")

    results = [run_case(case, store, now, activity, args.model) for case in spec["cases"]]
    retries = retry_checks(store, activity)

    metrics = {}
    for metric in (*THRESHOLDS, *INFO_METRICS, *(MODEL_METRICS if args.model == "codex" else ())):
        if metric == "retry_idempotent":
            metrics[metric] = {"rate": sum(retries.values()) / len(retries), "n": len(retries)}
            continue
        overall, n = rate(results, metric)
        core, n_core = rate(results, metric, "core")
        probe, n_probe = rate(results, metric, "probe")
        metrics[metric] = {"rate": overall, "n": n, "core": core, "n_core": n_core, "probe": probe, "n_probe": n_probe}
    # Headline "assistant quality" from Ideation: respects filters AND cites valid evidence (or correctly falls back).
    quality = [r["scores"]["filter_respect"] and r["scores"].get("citation_validity", True)
               and r["scores"]["fallback_correct"] for r in results]
    core_quality = [q for q, r in zip(quality, results) if r["set"] == "core"]
    metrics["assistant_quality"] = {"rate": round(sum(quality) / len(quality), 4), "n": len(quality),
                                    "core": round(sum(core_quality) / len(core_quality), 4), "n_core": len(core_quality)}

    # Probe cases are phrasing the deterministic parser is known not to cover; they are reported, and
    # gated only with --strict, so a known parser gap does not hide regressions in the core contract.
    def gated(m):
        return metrics[m]["rate"] if args.strict or "core" not in metrics[m] else metrics[m]["core"]

    failed_gates = {m: gated(m) for m, t in THRESHOLDS.items() if gated(m) is not None and gated(m) < t}
    model_info = {"mode": args.model, "model": next((r["model"] for r in results if r.get("model") not in (None, "mock")),
                                                    "mock" if args.model == "mock" else llm.model_name())}
    if activity.latencies:
        lat = sorted(activity.latencies)
        model_info.update(calls=len(lat), latency_mean_s=round(sum(lat) / len(lat), 2),
                          latency_max_s=lat[-1])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = {"generated_at": stamp, "eval_clock": spec["now"], "case_count": len(results),
              "llm": model_info, "limit": args.limit,
              "thresholds": THRESHOLDS, "gate_scope": "all" if args.strict else "core", "metrics": metrics, "retry_checks": retries,
              "passed": not failed_gates, "failed_gates": failed_gates,
              "mlflow": {"experiment": EXPERIMENT, "run_id": None}, "cases": results}

    if backend():  # online only when MLFLOW_TRACKING_URI is set
        activity.close()
        run_id = activity.run_id
        if run_id:
            _, client = backend()
            safe(client.set_tag, run_id, "source", "eval-suite")
            safe(client.set_tag, run_id, "llm_mode", args.model)
            if model_info.get("model"):
                safe(client.set_tag, run_id, "llm_model", str(model_info["model"]))
            if "latency_mean_s" in model_info:
                safe(client.log_metric, run_id, "eval_llm_latency_mean_s", model_info["latency_mean_s"])
            for name, values in metrics.items():
                if values["rate"] is not None:
                    safe(client.log_metric, run_id, f"eval_{name}", values["rate"])
                if values.get("core") is not None:
                    safe(client.log_metric, run_id, f"eval_core_{name}", values["core"])
            safe(client.log_metric, run_id, "eval_passed", int(not failed_gates))
            safe(client.log_text, run_id, json.dumps(report, indent=2, default=str), "eval_report.json")
        report["mlflow"]["run_id"] = run_id

    out_dir = tracking.RUNS / "evals"
    out_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, indent=2, default=str)
    (out_dir / f"{stamp}.json").write_text(text, encoding="utf-8")
    published = PUBLISHED if args.model == "mock" and not args.limit else PUBLISHED.with_name(
        f"latest-{args.model}{'-limit' if args.limit else ''}.json")
    published.parent.mkdir(parents=True, exist_ok=True)
    published.write_text(text, encoding="utf-8")

    if args.json:
        print(text)
    else:
        print_report(report, out_dir / f"{stamp}.json", published)
    return 1 if failed_gates else 0


def print_report(report, path, published=PUBLISHED):
    cols = ("filter_respect", "citation_validity", "fallback_correct", "unknowns_surfaced", "parse_match")
    mark = {True: "ok", False: "FAIL", None: "-"}
    print(f"{'case':36} {'set':5} {'failure':20} {'outcome':12} " + " ".join(f"{c[:9]:>9}" for c in cols))
    for r in report["cases"]:
        print(f"{r['id'][:36]:36} {r['set']:5} {r['failure'][:20]:20} {r['outcome']:12} "
              + " ".join(f"{mark[r['scores'].get(c)]:>9}" for c in cols))
        for listing, why in r["violations"].items():
            print(f"{'':38}! {listing}: {', '.join(why)}")
    print("\nRates (overall | core | probe):")
    for name, m in report["metrics"].items():
        gate = report["thresholds"].get(name)
        split = f" | {m['core']} | {m.get('probe', '-')}" if "core" in m else ""
        print(f"  {name:20} {m['rate']}{split}  (n={m['n']})" + (f"  gate>={gate}" if gate is not None else ""))
    print(f"  retry checks: {report['retry_checks']}")
    print(f"\nGate scope: {report['gate_scope']} cases")
    print(f"{'PASSED' if report['passed'] else 'FAILED gates: ' + json.dumps(report['failed_gates'])}")
    print(f"Model: {json.dumps(report['llm'])}")
    print(f"Report: {path}\nPublished: {published}")
    if report["mlflow"]["run_id"]:
        print(f"MLflow run {report['mlflow']['run_id']} in experiment {report['mlflow']['experiment']}")


if __name__ == "__main__":
    sys.exit(main())

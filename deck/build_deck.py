"""Build the Event Finder class deck: one self-contained HTML file with the vendored deck shell.

    python deck/build_deck.py

Reads deck/event_finder_slides.template.html, fills {{DATA}} and the {{...}} placeholders with the REAL numbers of
this repository's runs, then runs tools/deckshell.py (vendored deck shell) to write deck/Event_Finder_Presentation.html.

Sources, read at build time so re-running refreshes the deck:
  scenarios/published/latest.json   latest scenario suite (required for the scenario slide; placeholders if missing)
  evals/published/latest.json       latest assistant quality eval (optional; the slide says how to produce it)
  scenarios/published/agent-latest.json, evals/published/agent-latest.json
                                    latest agent scenario suite and agent eval (optional; the agent slide says how
                                    to produce them when missing)
  scenarios/published/agent-simulated-latest.json
                                    latest LangWatch simulated-user run (optional; the agent slide shows it when present
                                    and says how to produce it when missing)
  data/*.json                       seed data counts
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DECK = ROOT / "deck"
OUT = DECK / "Event_Finder_Presentation.html"
SHELL = ROOT / "tools" / "deckshell.py"  # vendored deck shell
PHASES = {1: "Seeded discovery", 2: "Social workflow", 3: "Assistant"}


def load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def count(name: str) -> str:
    d = load(ROOT / "data" / f"{name}.json")
    if isinstance(d, dict):                     # {"listings": [...]} or {id: {...}}
        lists = [v for v in d.values() if isinstance(v, list)]
        d = lists[0] if len(lists) == 1 else d
    return str(len(d)) if d is not None else "?"


def scenarios() -> dict | None:
    s = load(ROOT / "scenarios" / "published" / "latest.json")
    if not s or not s.get("rows"):
        return None
    rows = [{"id": r["id"], "title": r.get("title", r["id"]), "category": r.get("category", ""),
             "phase": r.get("phase", 0), "passed": bool(r.get("passed")), "ms": round(float(r.get("ms") or 0), 1)}
            for r in s["rows"]]
    phases = []
    for ph in sorted({r["phase"] for r in rows}):
        sel = [r for r in rows if r["phase"] == ph]
        phases.append({"phase": ph, "name": PHASES.get(ph, f"Phase {ph}"), "n": len(sel),
                       "passed": sum(r["passed"] for r in sel)})
    n = s.get("n", len(rows))
    passed = s.get("passed", sum(r["passed"] for r in rows))
    return {"id": s.get("suite_id", "?"), "mode": s.get("mode", "?"), "n": n, "passed": passed,
            "rate": s.get("pass_rate", passed / n if n else 0), "seconds": s.get("seconds"), "rows": rows,
            "phases": phases}


def _pct(v) -> str:
    return f"{round(float(v) * 100, 1):g}%" if isinstance(v, (int, float)) and not isinstance(v, bool) else "-"


def evaluation() -> dict | None:
    """Read evals/published/latest.json into one display shape: stat tiles, a metric table, a case table.

    Knows the evals/run_eval.py shape (metrics -> {rate, n, core, probe}, thresholds, cases with violations) and falls
    back to "any 0..1 numbers + any row list" so a changed eval format still builds.
    """
    e = load(ROOT / "evals" / "published" / "latest.json")
    if not isinstance(e, dict):
        return None
    thr = e.get("thresholds") or {}
    raw = e.get("metrics") or {}
    metrics = []
    for name, m in raw.items():
        m = m if isinstance(m, dict) else {"rate": m}
        if not isinstance(m.get("rate"), (int, float)):
            continue
        metrics.append({"name": name, "rate": m["rate"], "n": m.get("n"), "core": m.get("core"),
                        "n_core": m.get("n_core"), "probe": m.get("probe"), "n_probe": m.get("n_probe"),
                        "threshold": thr.get(name), "gated": name in thr})
    if not metrics:                                   # generic fallback: top-level 0..1 numbers
        metrics = [{"name": k, "rate": v, "threshold": thr.get(k), "gated": k in thr} for k, v in e.items()
                   if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1 and k != "passed"]
    cases = next((e[k] for k in ("cases", "rows", "results") if isinstance(e.get(k), list)), [])
    cases = [c for c in cases if isinstance(c, dict)]
    by = {m["name"]: m for m in metrics}
    scope = e.get("gate_scope", "all")
    gate = e.get("passed")
    stats = [[str(e.get("case_count", len(cases))), "cases (core + probe)"]]
    if gate is not None:
        stats.append(["PASS" if gate else "FAIL", f"release gate on {scope} cases" + (
            "" if gate else f" · failed: {', '.join(e.get('failed_gates') or {})}")])
    for key, label in (("assistant_quality", "assistant quality"), ("citation_validity", "citation validity")):
        if key in by:
            m = by[key]
            v = m["core"] if scope == "core" and m.get("core") is not None else m["rate"]
            stats.append([_pct(v), f"{label} ({scope})"])
    for m in metrics:
        if len(stats) >= 4:
            break
        if m["name"] not in ("assistant_quality", "citation_validity"):
            stats.append([_pct(m["rate"]), m["name"].replace("_", " ")])
    flagged = [c for c in cases if c.get("violations") or (c.get("expected_outcome") and c.get("outcome") != c.get("expected_outcome"))]
    case_rows = [{"case": c.get("id", "?"), "set": c.get("set", ""), "question": c.get("question", ""),
                  "outcome": f"{c.get('outcome', '?')} (expected {c.get('expected_outcome', '?')})",
                  "violations": "; ".join(f"{k}: {', '.join(map(str, v)) if isinstance(v, list) else v}"
                                          for k, v in (c.get("violations") or {}).items()) or "-"}
                 for c in flagged][:6]
    head = by.get("assistant_quality") or (metrics[0] if metrics else None)
    headline = (f"{'gate PASS' if gate else 'gate FAIL'} · " if gate is not None else "") + (
        f"{head['name'].replace('_', ' ')} {_pct(head['core'] if scope == 'core' and head.get('core') is not None else head['rate'])} {scope}"
        if head else f"{len(cases)} cases")
    ident = e.get("generated_at") or e.get("eval_id") or "latest"
    run = (e.get("mlflow") or {}).get("run_id") if isinstance(e.get("mlflow"), dict) else None
    return {"stats": stats, "metrics": metrics, "cases": case_rows, "headline": headline, "scope": scope,
            "note": f"evals/published/latest.json · generated {ident}" + (f" · MLflow run {run[:8]}" if run else "")
                    + " · re-run: python -m evals.run_eval"}


def simulated() -> dict | None:
    """The LangWatch simulated-user run (scenarios/published/agent-simulated-latest.json), or None when it is missing or
    unreadable. A scenario passes only when the LLM judge AND the code expectations pass."""
    s = load(ROOT / "scenarios" / "published" / "agent-simulated-latest.json")
    if not isinstance(s, dict) or not isinstance(s.get("rows"), list):
        return None
    rows = []
    for r in s["rows"]:
        if not isinstance(r, dict):
            continue
        turns = r.get("turns")
        failed = r.get("criteria_failed") or []
        rows.append({"id": r.get("id", "?"), "title": r.get("title", r.get("id", "?")), "passed": bool(r.get("passed")),
                     "judge": bool(r.get("judge_passed")), "code": bool(r.get("expectations_passed")),
                     "turns": len(turns) if isinstance(turns, list) else (turns if isinstance(turns, int) else "-"),
                     "why": "; ".join(map(str, failed if isinstance(failed, list) else [failed]))[:160]
                            or (r.get("error") or "")[:160]})
    n = s.get("n", len(rows))
    return {"n": n, "passed": s.get("passed", sum(r["passed"] for r in rows)),
            "judge_passed": s.get("judge_passed", sum(r["judge"] for r in rows)),
            "expectations_passed": s.get("expectations_passed", sum(r["code"] for r in rows)),
            "turns": s.get("turns", "-"), "hitl_violations": s.get("hitl_violations", "-"),
            "seconds": s.get("seconds"), "mode": s.get("mode", "?"), "via": s.get("simulator_via", "?"),
            "id": s.get("suite_id", "?"), "rows": rows}


def agent() -> dict:
    """The agent slide's data: scenario suite, simulated users and eval from the published JSON. Any part may be None
    (missing)."""
    out = {"scenarios": None, "eval": None, "simulated": simulated()}
    s = load(ROOT / "scenarios" / "published" / "agent-latest.json")
    if isinstance(s, dict) and s.get("rows"):
        rows = [{"id": r.get("id", "?"), "title": r.get("title", r.get("id", "?")), "passed": bool(r.get("passed")),
                 "turns": len(r.get("turns_script") or r.get("turns") or [])} for r in s["rows"]]
        n = s.get("n", len(rows))
        out["scenarios"] = {"n": n, "passed": s.get("passed", sum(r["passed"] for r in rows)), "mode": s.get("mode", "?"),
                            "turns": s.get("turns", sum(r["turns"] for r in rows)),
                            "turn_pass_rate": s.get("turn_pass_rate"), "hitl_violations": s.get("hitl_violations", "-"),
                            "seconds": s.get("seconds"), "id": s.get("suite_id", "?"), "rows": rows}
    e = load(ROOT / "evals" / "published" / "agent-latest.json")
    if isinstance(e, dict) and isinstance(e.get("metrics"), dict):
        gates = e.get("gates") or {}
        metrics = [{"name": k, "rate": v.get("rate"), "n": v.get("n"), "gate": gates.get(k)}
                   for k, v in e["metrics"].items() if isinstance(v, dict) and isinstance(v.get("rate"), (int, float))]
        out["eval"] = {"passed": bool(e.get("passed")), "case_count": e.get("case_count", "?"),
                       "cases_passed": e.get("cases_passed", "?"), "turn_count": e.get("turn_count", "?"),
                       "mode": (e.get("llm") or {}).get("mode", "?"), "latency": e.get("latency") or {},
                       "metrics": metrics,
                       "note": f"evals/published/agent-latest.json · generated {e.get('generated_at', '?')} · "
                               "re-run: python -m evals.run_agent_eval"}
    return out


def agent_headline(a: dict) -> str:
    parts = []
    if a["scenarios"]:
        parts.append(f"{a['scenarios']['passed']}/{a['scenarios']['n']} scenarios")
    if a.get("simulated"):
        parts.append(f"{a['simulated']['passed']}/{a['simulated']['n']} simulated users")
    if a["eval"]:
        parts.append(f"eval {'PASS' if a['eval']['passed'] else 'FAIL'}")
    return " · ".join(parts) or "not run yet (python -m scenarios.agent_runner)"


def main() -> None:
    sc, ev, ag = scenarios(), evaluation(), agent()
    data = {"scenarios": sc, "eval": ev, "agent": ag}
    src = (DECK / "event_finder_slides.template.html").read_text(encoding="utf-8")
    fills = {
        "N_LISTINGS": count("listings"), "N_PEOPLE": count("people"), "N_REVIEWS": count("reviews"),
        "SC_N": str(sc["n"]) if sc else "17",
        "SC_PASSED": f"{sc['passed']}/{sc['n']}" if sc else "not run yet",
        "SC_RATE": f"{round(sc['rate'] * 100)}%" if sc else "-",
        "SC_SECS": f"{sc['seconds']} s" if sc and sc.get("seconds") is not None else "-",
        "SC_ID": sc["id"] if sc else "run python -m scenarios.runner",
        "SC_MODE": sc["mode"] if sc else "-",
        "EVAL_HEADLINE": ev["headline"] if ev else "not run yet (python -m evals.run_eval)",
        "AGENT_HEADLINE": agent_headline(ag),
    }
    for k, v in fills.items():
        src = src.replace("{{" + k + "}}", v)
    src = src.replace("{{DATA}}", json.dumps(data).replace("</", "<\\/"))
    built = DECK / "event_finder_slides.html"
    built.write_text(src, encoding="utf-8")
    subprocess.run([sys.executable, str(SHELL), str(built), str(OUT)], check=True)
    print(f"deck: {OUT} ({OUT.stat().st_size // 1024} KB) · scenarios {fills['SC_PASSED']} · eval {fills['EVAL_HEADLINE']} · agent {fills['AGENT_HEADLINE']}")


if __name__ == "__main__":
    main()

"""Build docs/agent_workflow.html: the Event Finder agent graph, generated from and checked against the code.

    .venv/bin/python docs/build_agent_doc.py

The build FAILS (AssertionError, exit 1) when the documentation drifts from the code:
  * the documented nodes and edges below must equal build_graph().get_graph() exactly;
  * event_finder.agent.state.NODES must list the same nodes;
  * the mermaid diagram in docs/agent.md §2 must have exactly the compiled edges;
  * the node table in docs/agent.md §3, the tool table in §6 and the intent table in §4 must list exactly the compiled
    nodes, the TOOLS registry and state.INTENTS.
The tool table, intents, plans, router functions and draw_mermaid() text in the page are read from the modules.
Replays come from scenarios/published/agent-latest.json (skipped when missing). One self-contained offline file.
"""
from __future__ import annotations

import html
import inspect
import json
import os
import re
import sys
from importlib.metadata import version
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ["MLFLOW_TRACKING_URI"] = ""          # building the doc never talks to MLflow

from event_finder.agent import graph as G, nodes as N, state as ST, tools as T  # noqa: E402

OUT = ROOT / "docs" / "agent_workflow.html"
GUIDE = ROOT / "docs" / "agent.md"
REPLAYS = ROOT / "scenarios" / "published" / "agent-latest.json"
E = html.escape

# ── documented nodes (kind: code | llm | tool | hitl | term) and their layout (box centre) ────────────────────────
NODES = {
    "__start__": dict(x=380, y=24, kind="term", title="START", purpose="run_turn() invokes the graph with fresh per-turn state."),
    "input_guard": dict(x=380, y=92, kind="code", purpose="Rules only: blocks prompt injection, harassment, requests for other people's private data, and dating.",
                        reads="message", writes="guard.input; when blocked intent=out_of_scope, outcome=refused, reply",
                        failure="Cannot fail. Blocked → fixed refusal → finalize."),
    "router": dict(x=380, y=182, kind="llm", purpose="Picks one of the intents and fills slots (filters, listing, person, party). Follow-ups (evidence, confirmation pushback, profile) and time picks (\"let's do 11\") are read from memory. Mock: rule_route(). Codex: strict ROUTER_SCHEMA, validated, falls back to the rules; pushback and time picks skip the model.",
                   reads="message, memory, history, mode", writes="intent, slots, clarify_question, router_source, model",
                   failure="Codex error → rule router. clarify / out_of_scope → finalize with fixed text."),
    "planner": dict(x=380, y=272, kind="code", purpose="A fixed, ordered tool plan per intent (at most MAX_PLAN_STEPS), in both modes.",
                    reads="intent, slots", writes="plan", failure="Cannot fail."),
    "tools": dict(x=380, y=362, kind="tool", purpose="Runs the plan with run_tool(): argument check, TOOL/RETRIEVER span, Store permission checks. Action tools only build a pending_action.",
                  reads="plan", writes="tool_calls, results, pending_action, listing_rows, retrieved_listings, retrieved_reviews",
                  failure="Never raises: errors become {error} with ok=false."),
    "responder": dict(x=380, y=452, kind="llm", purpose="Writes the reply from this turn's tool results only, citing review IDs. Mock: template. Codex: strict RESPONDER_SCHEMA.",
                      reads="intent, results, tool_calls, pending_action, message", writes="draft, reply, citations, listings",
                      failure="Model error → fallback."),
    "verifier": dict(x=380, y=542, kind="code", purpose="Code checks: cited reviews retrieved this turn, listings, prices, times and boroughs in the tool data, no premature 'sent/booked', no private data.",
                     reads="reply, citations, listings, retrieved_*, listing_rows, results, pending_action", writes="verified, problems",
                     failure="Problems → reviser (once) → fallback."),
    "reviser": dict(x=640, y=542, kind="llm", purpose="One retry with the verifier's problems listed (MAX_REVISIONS).",
                    reads="problems + responder inputs", writes="new draft, revisions", failure="Model error → fallback."),
    "fallback": dict(x=640, y=642, kind="code", purpose="Plain tool results without model text or citations (regular search for outings).",
                     reads="responder_error / problems, results, slots", writes="reply, verified=false, outcome=fallback, fallback_reason",
                     failure="Runs search_listings itself when an outing turn has no search yet."),
    "output_guard": dict(x=380, y=732, kind="code", purpose="Drops sentences that tie another person to private data, then escapes Markdown.",
                         reads="reply, tool_calls", writes="reply, guard.output", failure="Cannot fail."),
    "confirm_gate": dict(x=640, y=822, kind="hitl", purpose="A pending action stops here: the user must confirm the exact action with confirm_action().",
                         reads="pending_action, reply", writes="reply (+ 'Nothing has been sent yet'), outcome=needs_confirmation", failure="-"),
    "finalize": dict(x=380, y=912, kind="code", purpose="Default outcome 'answered'; updates thread memory (last listings, focus, person, meetup, clarify, pending_id, offered_times) and history.",
                     reads="outcome, intent, slots, listings, results, pending_action, memory, history", writes="outcome, memory, history", failure="-"),
    "__end__": dict(x=380, y=988, kind="term", title="END", purpose="run_turn() builds the result dict, tags the trace and logs feedback."),
}

EDGES = {  # (source, target): (router function, condition)
    ("__start__", "input_guard"): ("", "always"),
    ("input_guard", "router"): ("r_after_input_guard", "guard.input == ok"),
    ("input_guard", "finalize"): ("r_after_input_guard", "blocked"),
    ("router", "planner"): ("r_after_router", "an answerable intent"),
    ("router", "finalize"): ("r_after_router", "clarify / out_of_scope"),
    ("planner", "tools"): ("", "always"),
    ("tools", "responder"): ("", "always"),
    ("responder", "verifier"): ("r_after_responder", "draft ready"),
    ("responder", "fallback"): ("r_after_responder", "model error"),
    ("verifier", "output_guard"): ("r_after_verifier", "verified"),
    ("verifier", "reviser"): ("r_after_verifier", "failed, revisions < MAX_REVISIONS"),
    ("verifier", "fallback"): ("r_after_verifier", "failed again"),
    ("reviser", "verifier"): ("r_after_reviser", "draft ready"),
    ("reviser", "fallback"): ("r_after_reviser", "model error"),
    ("fallback", "output_guard"): ("", "always"),
    ("output_guard", "confirm_gate"): ("r_after_output_guard", "pending_action"),
    ("output_guard", "finalize"): ("r_after_output_guard", "no pending action"),
    ("confirm_gate", "finalize"): ("", "always"),
    ("finalize", "__end__"): ("", "always"),
}

PATHS = {  # hand-routed so no edge crosses a box (boxes are 160x44)
    ("__start__", "input_guard"): "M380 38V70",
    ("input_guard", "router"): "M380 114V160",
    ("input_guard", "finalize"): "M300 92H182Q170 92 170 104V912Q170 924 182 924H300",
    ("router", "planner"): "M380 204V250",
    ("router", "finalize"): "M300 182H222Q210 182 210 194V888Q210 900 222 900H300",
    ("planner", "tools"): "M380 294V340",
    ("tools", "responder"): "M380 384V430",
    ("responder", "verifier"): "M380 474V520",
    ("responder", "fallback"): "M460 452H748Q760 452 760 464V630Q760 642 748 642H720",
    ("verifier", "output_guard"): "M380 564V710",
    ("verifier", "reviser"): "M460 534H560",
    ("verifier", "fallback"): "M430 564V630Q430 642 442 642H560",
    ("reviser", "verifier"): "M560 552H460",
    ("reviser", "fallback"): "M640 564V620",
    ("fallback", "output_guard"): "M640 664V716Q640 726 628 726H460",
    ("output_guard", "confirm_gate"): "M460 742H628Q640 742 640 754V800",
    ("output_guard", "finalize"): "M380 754V890",
    ("confirm_gate", "finalize"): "M640 844V900Q640 912 628 912H460",
    ("finalize", "__end__"): "M380 934V974",
}
LABELS = {("input_guard", "finalize"): (176, 300, "blocked"), ("router", "finalize"): (216, 340, "clarify · out_of_scope"),
          ("responder", "fallback"): (600, 445, "model error"), ("verifier", "reviser"): (468, 527, "failed"),
          ("verifier", "fallback"): (446, 634, "failed again"), ("output_guard", "confirm_gate"): (470, 757, "pending action"),
          ("output_guard", "finalize"): (388, 830, "no action")}


# ── checks ──────────────────────────────────────────────────────────────────────────────────────────────────────
def section(text: str, number: int) -> str:
    match = re.search(rf"^## {number}\. .*?(?=^## {number + 1}\. |\Z)", text, re.M | re.S)
    assert match, f"docs/agent.md has no section {number}"
    return match.group(0)


def mermaid_edges(block: str) -> set[tuple[str, str]]:
    """Edges of a mermaid flowchart, with node aliases (IG[input_guard], S([START])) resolved to graph names."""
    alias = {"START": "__start__", "END": "__end__"}
    names = {}
    for ident, label in re.findall(r"\b([A-Za-z_]+)\s*[\[(]+\[?\(?([A-Za-z_]+)", block):
        names[ident] = alias.get(label, label)
    edges = set()
    for line in block.splitlines():
        parts = re.split(r"\s*-->\s*(?:\|[^|]*\|\s*)?", line.strip())
        if len(parts) < 2:
            continue
        ids = [re.match(r"[A-Za-z_]+", p).group(0) for p in parts if re.match(r"[A-Za-z_]+", p)]
        edges |= {(names.get(a, a), names.get(b, b)) for a, b in zip(ids, ids[1:])}
    return edges


def first_column(table_text: str) -> set[str]:
    return set(re.findall(r"^\| `([a-z_]+)` \|", table_text, re.M))


def check():
    g = G.build_graph().get_graph()
    compiled = {(e.source, e.target): bool(e.conditional) for e in g.edges}
    assert set(g.nodes) == set(NODES), f"nodes differ from the compiled graph: {set(g.nodes) ^ set(NODES)}"
    assert set(compiled) == set(EDGES) == set(PATHS), f"edges differ: {set(compiled) ^ set(EDGES)} / {set(compiled) ^ set(PATHS)}"
    real = [n for n in NODES if not n.startswith("__")]
    assert set(ST.NODES) == set(real), f"state.NODES differs: {set(ST.NODES) ^ set(real)}"
    assert set(N.NODE_FUNCS) == set(real), f"nodes.NODE_FUNCS differs: {set(N.NODE_FUNCS) ^ set(real)}"
    for (s, d), (fn, _) in EDGES.items():
        assert bool(fn) == compiled[(s, d)], f"{s}->{d}: documented router {fn!r} but conditional={compiled[(s, d)]}"
        assert not fn or hasattr(N, fn), f"router function {fn} not found in nodes.py"

    guide = GUIDE.read_text(encoding="utf-8")
    graph_section = section(guide, 2)
    block = re.search(r"```mermaid\n(.*?)```", graph_section, re.S)
    assert block, "docs/agent.md §2 has no mermaid diagram"
    drawn = mermaid_edges(block.group(1))
    assert drawn == set(compiled), f"docs/agent.md §2 diagram differs from the graph: {drawn ^ set(compiled)}"
    n_cond = sum(compiled.values())
    assert f"{len(real)} nodes and {len(compiled)} edges" in graph_section and f"{n_cond} of them conditional" in graph_section, \
        "docs/agent.md §2 node/edge counts are out of date"
    assert first_column(section(guide, 3)) == set(real), f"docs/agent.md §3 node table: {first_column(section(guide, 3)) ^ set(real)}"
    assert first_column(section(guide, 6)) == set(T.TOOLS), f"docs/agent.md §6 tool table: {first_column(section(guide, 6)) ^ set(T.TOOLS)}"
    assert first_column(section(guide, 4)) >= set(ST.INTENTS), f"docs/agent.md §4 intents missing: {set(ST.INTENTS) - first_column(section(guide, 4))}"
    return g, compiled


# ── page parts ──────────────────────────────────────────────────────────────────────────────────────────────────
KIND = {"code": ("code", "#0e7490"), "llm": ("LLM in codex mode", "#7c3aed"), "tool": ("tools", "#0b8a6f"),
        "hitl": ("human in the loop", "#d97706"), "term": ("", "#334155")}


def graph_svg(compiled) -> str:
    out = ['<svg id="wf" viewBox="120 0 680 1010" role="img" aria-label="The compiled agent graph">',
           '<defs><marker id="ah" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
           '<path d="M0 0L10 5L0 10z" fill="currentColor"/></marker></defs>']
    for (s, d), (fn, label) in EDGES.items():
        out.append(f'<path class="edge{" cond" if compiled[(s, d)] else ""}" data-s="{s}" data-d="{d}" d="{PATHS[(s, d)]}" '
                   f'marker-end="url(#ah)"><title>{E(s)} → {E(d)}: {E(label)}{f" ({fn})" if fn else ""}</title></path>')
    for (s, d), (x, y, text) in LABELS.items():
        out.append(f'<text class="el" x="{x}" y="{y}">{E(text)}</text>')
    for i, (n, d) in enumerate(NODES.items()):
        x, y = d["x"], d["y"]
        tag, col = KIND[d["kind"]]
        if d["kind"] == "term":
            out.append(f'<g class="node term" data-n="{n}" style="--i:{i}"><circle cx="{x}" cy="{y}" r="14" fill="{col}"/>'
                       f'<text x="{x}" y="{y + 3}" text-anchor="middle" class="tt">{E(d["title"])}</text></g>')
        else:
            out.append(f'<g class="node" data-n="{n}" tabindex="0" style="--c:{col};--i:{i}"><rect x="{x - 80}" y="{y - 22}" width="160" height="44" rx="11"/>'
                       f'<text x="{x}" y="{y - 2}" text-anchor="middle" class="nt">{E(n)}</text>'
                       f'<text x="{x}" y="{y + 14}" text-anchor="middle" class="nk">{E(tag)}</text></g>')
    out.append('<circle id="dot" r="6" cx="-20" cy="-20"/></svg>')
    return "".join(out)


def replays() -> list[dict]:
    try:
        suite = json.loads(REPLAYS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = []
    for row in suite.get("rows") or []:
        turns = [{"text": t.get("text", ""), "nodes": t.get("nodes") or [], "intent": t.get("intent"),
                  "outcome": t.get("outcome"), "tools": t.get("tools") or [], "reply": (t.get("reply") or "")[:400],
                  "passed": t.get("passed")} for t in row.get("turns") or []]
        if turns:
            rows.append({"id": row["id"], "title": row.get("title", row["id"]), "actor": row.get("actor"),
                         "passed": row.get("passed"), "turns": turns})
    return rows


def plans() -> list[tuple[str, str]]:
    slots = {"listing": "park", "person": "maya", "meetup": "<meetup id>", "party": 2, "activities": ["Walking"],
             "boroughs": ["Brooklyn"], "quiet": True}
    out = []
    for intent in ST.INTENTS:
        steps = N.make_plan(intent, dict(slots))
        out.append((intent, " → ".join(f"{s['tool']}({', '.join(f'{k}={v}' for k, v in s['args'].items())})" for s in steps)
                    or "no tools: fixed reply, straight to finalize"))
    return out


def src(obj) -> str:
    return inspect.getsource(obj).rstrip()


def build():
    g, compiled = check()
    rp = replays()
    node_rows = "".join(
        f"<tr><td><code>{E(n)}</code></td><td>{E(KIND[d['kind']][0])}</td><td>{E(d['purpose'])}</td><td class='small'>{E(d.get('reads', ''))}</td>"
        f"<td class='small'>{E(d.get('writes', ''))}</td><td class='small'>{E(d.get('failure', ''))}</td></tr>"
        for n, d in NODES.items() if d["kind"] != "term")
    edge_rows = "".join(
        f"<tr><td><code>{E(s)}</code> → <code>{E(d)}</code></td><td>{'conditional' if compiled[(s, d)] else 'fixed'}</td>"
        f"<td><code>{E(fn) or '-'}</code></td><td>{E(lb)}</td></tr>" for (s, d), (fn, lb) in EDGES.items())
    tool_rows = "".join(
        f"<tr><td><code>{E(t.name)}</code></td><td>{'<b>action</b>' if t.kind == 'action' else 'read'}</td>"
        f"<td>{'RETRIEVER' if t.name in T.RETRIEVERS else 'TOOL'}</td><td>{E(t.description)}</td>"
        f"<td class='small mono'>{E(', '.join(f'{a}{'*' if r.get('required') else ''}: {r.get('type')}' for a, r in t.args.items()) or '-')}</td></tr>"
        for t in T.TOOLS.values())
    plan_rows = "".join(f"<tr><td><code>{E(i)}</code></td><td class='small mono'>{E(p)}</td></tr>" for i, p in plans())
    routers = "\n\n".join(src(getattr(N, fn)) for fn in sorted({fn for fn, _ in EDGES.values() if fn},
                                                                  key=lambda f: list(NODES).index(f.replace("r_after_", ""))))
    replay_btns = "".join(f'<button data-r="{i}" class="{"" if r["passed"] else "bad"}">{E(r["id"].replace("agent-", ""))}</button>'
                          for i, r in enumerate(rp))
    data = {"nodes": {n: {k: v for k, v in d.items() if k not in ("x", "y")} for n, d in NODES.items()},
            "edges": [{"s": s, "d": d, "fn": fn, "label": lb, "cond": compiled[(s, d)]} for (s, d), (fn, lb) in EDGES.items()],
            "replays": rp}
    page = TEMPLATE.format(
        graph=graph_svg(compiled), node_rows=node_rows, edge_rows=edge_rows, tool_rows=tool_rows, plan_rows=plan_rows,
        routers=E(routers), build_src=E(src(G.build_graph)), mermaid=E(g.draw_mermaid()), replay_btns=replay_btns,
        n_nodes=len(ST.NODES), n_edges=len(compiled), n_cond=sum(compiled.values()), n_tools=len(T.TOOLS), n_action=sum(t.kind == "action" for t in T.TOOLS.values()),
        n_intents=len(ST.INTENTS), n_rep=len(rp), max_rev=ST.MAX_REVISIONS, max_steps=ST.MAX_PLAN_STEPS,
        langgraph=version("langgraph"), replay_note=(f"{len(rp)} scenarios from scenarios/published/agent-latest.json"
                                                     if rp else "no published agent scenario run yet: python -m scenarios.agent_runner"),
        data=json.dumps(data).replace("</", "<\\/"))
    OUT.write_text(page, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({OUT.stat().st_size // 1024} KB) · {len(ST.NODES)} nodes and {len(compiled)} edges "
          f"verified against the compiled graph and docs/agent.md · {len(T.TOOLS)} tools · {len(rp)} replays")


TEMPLATE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Event Finder agent · the LangGraph workflow</title>
<meta name="description" content="The Event Finder agent graph, generated from the code and checked against the compiled LangGraph.">
<style>
:root{{--bg:#0b1220;--panel:#111b2e;--panel2:#16233a;--ink:#e7eef8;--muted:#9fb3c8;--line:#24344f;--accent:#f97316;--ok:#22c55e;--bad:#ef4444}}
body.light{{--bg:#f7f8fb;--panel:#fff;--panel2:#eef2f8;--ink:#0f172a;--muted:#475569;--line:#dbe3ee}}
*{{box-sizing:border-box}} html{{scroll-behavior:smooth}}
body{{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif}}
body::before{{content:"";position:fixed;inset:0;z-index:-1;background:radial-gradient(1200px 600px at 80% -10%,color-mix(in srgb,var(--accent) 16%,transparent),transparent),radial-gradient(900px 500px at -10% 30%,color-mix(in srgb,#7c3aed 14%,transparent),transparent)}}
nav{{position:sticky;top:0;z-index:5;display:flex;gap:6px;align-items:center;flex-wrap:wrap;padding:10px 22px;background:color-mix(in srgb,var(--bg) 88%,transparent);backdrop-filter:blur(8px);border-bottom:1px solid var(--line)}}
nav b{{margin-right:10px}} nav a{{color:var(--muted);text-decoration:none;font-size:14px;padding:4px 9px;border-radius:8px}} nav a:hover{{background:var(--panel2);color:var(--ink)}} nav button{{margin-left:auto}}
main{{max-width:1240px;margin:0 auto;padding:0 22px 80px}} section{{padding:30px 0 12px;border-bottom:1px solid var(--line)}}
h1{{font-size:clamp(28px,4vw,42px);line-height:1.15;margin:8px 0 10px}} h2{{margin:0 0 8px}} .lede{{color:var(--muted);font-size:18px;max-width:900px}}
.kicker{{color:var(--accent);font-weight:800;letter-spacing:.12em;font-size:12px;text-transform:uppercase}}
.small{{font-size:13px}} .mono{{font-family:ui-monospace,Menlo,monospace}} .muted{{color:var(--muted)}}
.stat{{display:flex;gap:12px;flex-wrap:wrap;margin:18px 0}} .stat>div{{flex:1;min-width:130px;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:12px 14px;animation:rise .6s both;animation-delay:calc(var(--i,0)*80ms)}}
.stat b{{display:block;font-size:28px;color:var(--accent)}} .stat span{{color:var(--muted);font-size:13px}}
@keyframes rise{{from{{opacity:0;transform:translateY(10px)}}}}
.wfwrap{{display:grid;grid-template-columns:minmax(0,1.3fr) minmax(300px,1fr);gap:16px;align-items:start}}
#wf{{width:100%;max-height:900px;background:var(--panel);border:1px solid var(--line);border-radius:16px;color:#64748b}}
#wf .edge{{fill:none;stroke:#64748b;stroke-width:2;opacity:.75;transition:all .25s}} #wf .edge.cond{{stroke-dasharray:6 5}}
#wf .edge.hot{{stroke:var(--accent);opacity:1;stroke-width:3.2;color:var(--accent);stroke-dasharray:8 6;animation:dash 1s linear infinite}}
#wf .dim{{opacity:.2}} @keyframes dash{{to{{stroke-dashoffset:-28}}}}
#wf .el{{fill:var(--muted);font-size:10.5px}}
#wf .node{{cursor:pointer;animation:rise .5s both;animation-delay:calc(var(--i)*60ms)}}
#wf .node rect{{fill:var(--panel2);stroke:var(--c);stroke-width:2.2;transition:all .25s}}
#wf .node:hover rect,#wf .node.sel rect{{fill:color-mix(in srgb,var(--c) 24%,var(--panel2))}}
#wf .node.lit rect{{fill:color-mix(in srgb,var(--c) 48%,var(--panel2));stroke-width:3.5;filter:drop-shadow(0 0 9px var(--c))}}
#wf .nt{{fill:var(--ink);font-weight:800;font-size:14px}} #wf .nk{{fill:var(--muted);font-size:10px;text-transform:uppercase;letter-spacing:.08em}} #wf .tt{{fill:#fff;font-size:7.5px;font-weight:800}}
#dot{{fill:var(--accent);filter:drop-shadow(0 0 6px var(--accent))}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:14px 16px}}
#panel{{position:sticky;top:64px}} #panel dl{{display:grid;grid-template-columns:80px 1fr;gap:4px 10px;font-size:13.5px}} #panel dt{{color:var(--muted)}}
.legend span{{margin-right:12px;font-size:13px;color:var(--muted)}} .sw{{display:inline-block;width:12px;height:12px;border-radius:3px;margin-right:5px;vertical-align:-1px}}
button{{background:var(--panel2);color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:6px 11px;font:inherit;font-size:13.5px;cursor:pointer}}
button:hover{{border-color:var(--accent)}} button.on{{background:var(--accent);color:#111;border-color:var(--accent)}} button.bad{{border-color:var(--bad)}}
.btns{{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}}
#rlog .t{{border-left:3px solid var(--line);padding:6px 10px;margin:8px 0;opacity:.3;transition:opacity .3s}} #rlog .t.on{{opacity:1;border-color:var(--accent)}}
.bubble{{border-radius:10px;padding:7px 10px;margin:4px 0;white-space:pre-wrap;font-size:13.5px}} .bu{{background:color-mix(in srgb,#3b82f6 18%,var(--panel2))}} .ba{{background:color-mix(in srgb,var(--accent) 14%,var(--panel2))}}
table{{width:100%;border-collapse:collapse;font-size:14px}} th,td{{text-align:left;padding:7px 9px;border-bottom:1px solid var(--line);vertical-align:top}} th{{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.06em}}
.tablewrap{{overflow-x:auto;border:1px solid var(--line);border-radius:12px;background:var(--panel)}}
code{{font-family:ui-monospace,Menlo,monospace;font-size:.92em;background:var(--panel2);padding:1px 5px;border-radius:5px}}
pre{{background:#0a1020;color:#d6e2f0;border:1px solid var(--line);border-radius:12px;padding:12px 14px;overflow:auto;font-size:12.5px;max-height:520px}} pre code{{background:none;padding:0}}
details summary{{cursor:pointer;color:var(--accent);margin:8px 0}}
@media(max-width:900px){{.wfwrap{{grid-template-columns:1fr}} #panel{{position:static}}}}
@media(prefers-reduced-motion:reduce){{*{{animation:none!important;transition:none!important}}}}
</style></head><body>
<nav><b>🗽 Event Finder · agent workflow</b><a href="#graph">Graph</a><a href="#replay">Replays</a><a href="#nodes">Nodes</a><a href="#edges">Edges</a>
<a href="#tools">Tools</a><a href="#plans">Plans</a><a href="#code">Code</a><a href="agent.md">Guide ↗</a>
<button onclick="document.body.classList.toggle('light')">◐ Theme</button></nav>
<main>
<section>
<div class="kicker">Generated from the code · checked against the compiled graph and docs/agent.md</div>
<h1>One agent turn: guard → route → plan → tools → respond → verify → guard → confirm</h1>
<p class="lede">The Event Finder agent is a LangGraph <code>StateGraph</code> (langgraph {langgraph}). Click a node for its job, inputs, outputs and failure path, or replay a real scenario to watch the path it took. Sending and booking always stop at <b>confirm_gate</b>.</p>
<div class="stat"><div style="--i:0"><b>{n_nodes}</b><span>nodes</span></div><div style="--i:1"><b>{n_edges}</b><span>edges incl. START/END ({n_cond} conditional)</span></div>
<div style="--i:2"><b>{n_tools}</b><span>tools ({n_action} action tools, never write)</span></div><div style="--i:3"><b>{n_intents}</b><span>intents</span></div>
<div style="--i:4"><b>{max_rev}</b><span>revision before fallback</span></div><div style="--i:5"><b>{n_rep}</b><span>replays</span></div></div>
</section>

<section id="graph"><h2>The compiled graph</h2>
<p class="legend"><span><i class="sw" style="background:#0e7490"></i>code</span><span><i class="sw" style="background:#7c3aed"></i>LLM in codex mode (rules/template in mock)</span><span><i class="sw" style="background:#0b8a6f"></i>tools</span><span><i class="sw" style="background:#d97706"></i>human in the loop</span><span>dashed = conditional edge</span></p>
<div class="wfwrap">{graph}
<div class="card" id="panel"><h3 id="pt">Click a node</h3><p id="pp" class="muted">Each node runs in its own MLflow span (CHAIN, or LLM for router / responder / reviser in codex mode) and appends its name to the turn's <code>nodes</code> path.</p><dl id="pd"></dl></div></div>
</section>

<section id="replay"><h2>Replays</h2>
<p class="muted small">{replay_note}. Each button replays the node path of every turn of that scenario (mock mode). CONFIRM / CANCEL turns run <code>confirm_action</code> / <code>cancel_action</code> outside the graph.</p>
<div class="btns" id="rbtns">{replay_btns}</div><div id="rlog"></div>
</section>

<section id="nodes"><h2>Nodes</h2><div class="tablewrap"><table><thead><tr><th>Node</th><th>Kind</th><th>Job</th><th>Reads</th><th>Writes</th><th>Failure path</th></tr></thead><tbody>{node_rows}</tbody></table></div></section>
<section id="edges"><h2>Edges</h2><div class="tablewrap"><table><thead><tr><th>Edge</th><th>Type</th><th>Router</th><th>Condition</th></tr></thead><tbody>{edge_rows}</tbody></table></div></section>
<section id="tools"><h2>Tools (from <code>tools.TOOLS</code>)</h2><p class="muted small">* = required argument. Every call goes through <code>run_tool()</code>: argument check, span, Store permission checks, errors returned as data.</p>
<div class="tablewrap"><table><thead><tr><th>Tool</th><th>Kind</th><th>Span</th><th>Description</th><th>Arguments</th></tr></thead><tbody>{tool_rows}</tbody></table></div></section>
<section id="plans"><h2>Plans per intent (from <code>nodes.make_plan</code>, at most {max_steps} steps)</h2><p class="muted small">Shown with example slots (listing=park, person=maya, party=2, activity Walking). <code>$top&lt;n&gt;</code> and <code>$options</code> are filled from earlier results.</p>
<div class="tablewrap"><table><thead><tr><th>Intent</th><th>Plan</th></tr></thead><tbody>{plan_rows}</tbody></table></div></section>
<section id="code"><h2>The code</h2>
<details open><summary>graph.build_graph()</summary><pre><code>{build_src}</code></pre></details>
<details><summary>Router functions (nodes.r_after_*)</summary><pre><code>{routers}</code></pre></details>
<details><summary>build_graph().get_graph().draw_mermaid()</summary><pre><code>{mermaid}</code></pre></details>
</section>
</main>
<script>
(function(){{
const D={data};
const $=s=>document.querySelector(s), $$=s=>[...document.querySelectorAll(s)];
const esc=x=>String(x??'').replace(/[&<>"]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}}[c]));
function show(n){{const d=D.nodes[n];if(!d)return;$$('#wf .node').forEach(g=>g.classList.toggle('sel',g.dataset.n===n));
 $('#pt').textContent=d.title||n;$('#pp').textContent=d.purpose||'';
 const out=D.edges.filter(e=>e.s===n).map(e=>`→ ${{e.d}} (${{e.label}})`).join('<br>');
 $('#pd').innerHTML=(d.reads?`<dt>reads</dt><dd>${{esc(d.reads)}}</dd>`:'')+(d.writes?`<dt>writes</dt><dd>${{esc(d.writes)}}</dd>`:'')+(d.failure?`<dt>failure</dt><dd>${{esc(d.failure)}}</dd>`:'')+(out?`<dt>next</dt><dd>${{esc(out).replace(/&lt;br&gt;/g,'<br>')}}</dd>`:'');
 $$('#wf .edge').forEach(p=>p.classList.toggle('hot',p.dataset.s===n||p.dataset.d===n));}}
$$('#wf .node').forEach(g=>{{g.addEventListener('click',()=>show(g.dataset.n));g.addEventListener('keydown',e=>{{if(e.key==='Enter')show(g.dataset.n);}});}});
let token=0;const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function walk(path,my){{$$('#wf .node,#wf .edge').forEach(x=>{{x.classList.add('dim');x.classList.remove('lit','hot');}});
 const full=['__start__',...path,'__end__'];const dot=$('#dot');
 for(let k=0;k<full.length;k++){{if(my!==token)return;const g=$(`#wf .node[data-n="${{full[k]}}"]`);if(g){{g.classList.remove('dim');g.classList.add('lit');}}
  if(k+1<full.length){{const p=$(`#wf .edge[data-s="${{full[k]}}"][data-d="${{full[k+1]}}"]`);if(p){{p.classList.remove('dim');p.classList.add('hot');
   const L=p.getTotalLength();for(let t=0;t<=1;t+=0.08){{if(my!==token)return;const pt=p.getPointAtLength(L*t);dot.setAttribute('cx',pt.x);dot.setAttribute('cy',pt.y);await sleep(16);}}}}}}
  await sleep(120);}}}}
async function replay(i){{const r=D.replays[i];const my=++token;$$('#rbtns button').forEach((b,j)=>b.classList.toggle('on',j===i));
 $('#rlog').innerHTML=`<p><b>${{esc(r.title)}}</b> · actor <code>${{esc(r.actor)}}</code> · ${{r.passed?'passed':'FAILED'}}</p>`+r.turns.map((t,k)=>`<div class="t" id="t${{k}}"><div class="bubble bu">${{esc(t.text)}}</div><div class="small muted">intent <code>${{esc(t.intent)}}</code> · outcome <code>${{esc(t.outcome)}}</code> · tools ${{t.tools.map(x=>`<code>${{esc(x)}}</code>`).join(' ')||'none'}} · path ${{esc((t.nodes||[]).join(' → '))}}</div>${{t.reply?`<div class="bubble ba">${{esc(t.reply.replace(/\\(\W)/g,'$1'))}}</div>`:''}}</div>`).join('');
 for(let k=0;k<r.turns.length;k++){{if(my!==token)return;$$('#rlog .t').forEach((el,j)=>el.classList.toggle('on',j===k));const nodes=r.turns[k].nodes.filter(n=>D.nodes[n]);
  if(nodes.length)await walk(nodes,my);else await sleep(700);await sleep(500);}}}}
$$('#rbtns button').forEach(b=>b.addEventListener('click',()=>replay(+b.dataset.r)));
}})();
</script></body></html>
"""

if __name__ == "__main__":
    build()

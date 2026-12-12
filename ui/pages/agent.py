"""Agent: a LangGraph chat agent with tools, a verifier, guards and human-in-the-loop confirmation.

One AgentSession per (Streamlit session, demo account, model mode). Every turn shows how the agent worked: the node
path, each tool call, the verifier and guard results, and a link to its MLflow trace. Sending an invitation or booking
only happens after the user presses Confirm on the exact action (docs/agent-design.md §5).
"""
import re

import pandas as pd
import streamlit as st

from event_finder import llm, tracking
from event_finder.fixtures import REVIEWS
from ui import common as c

try:  # the agent package is built in parallel: never let a missing or broken package crash the app
    from event_finder.agent import AgentSession, cancel_action, confirm_action, run_turn
    AGENT_ERROR = None
except Exception as exc:  # noqa: BLE001 - show any import problem as an info box
    AgentSession = run_turn = confirm_action = cancel_action = None
    AGENT_ERROR = f"{type(exc).__name__}: {exc}"

STARTERS = [
    "Quiet free walk in Brooklyn this Saturday",
    "What do reviews say about the Fort Greene makers market?",
    "Who should I meet?",
    "Plan a walk with Maya at Prospect Park",
    "What are my plans?",
]
OUTCOMES = {  # outcome -> (colour, label)
    "answered": ("green", "Answered"),
    "needs_confirmation": ("blue", "Needs your confirmation"),
    "clarify": ("orange", "Needs one more detail"),
    "refused": ("red", "Refused"),
    "fallback": ("orange", "Fallback: regular search"),
    "action_done": ("green", "Done"),
    "cancelled": ("gray", "Cancelled"),
}
REVIEW_INDEX = {rid: {"listing": lid, "topic": topic, "polarity": pol, "quote": quote}
                for lid, rows in REVIEWS.items() for rid, topic, pol, quote in rows}

c.header("Agent", "A LangGraph agent: guard → router → planner → tools → responder → verifier → guard. "
         "It reads only what you may see, cites reviews, and never sends or books without your confirmation.")

if AGENT_ERROR:
    st.info("The agent is being built - this page activates as soon as `event_finder.agent` imports. "
            "Meanwhile, try the Assistant page.", icon=":material/construction:")
    st.caption(f":gray[{AGENT_ERROR[:300]}]")
    st.stop()

store, me, act = c.store(), c.actor(), c.activity()


def plain(text, limit=4000):
    """Escape Markdown so model or listing text cannot render links, images or colour tags."""
    return re.sub(r"([\\`*_{}\[\]()<>#+!|:~$-])", r"\\\1", str(text))[:limit]


def reply_text(text):
    """The output guard escapes only unsafe markup (HTML, $, links); undo that, escape everything exactly once,
    and keep the reply's line breaks (Markdown hard breaks)."""
    unescaped = re.sub(r"\\(\W)", r"\1", str(text or ""))
    return "  \n".join(plain(line) for line in unescaped.split("\n"))


def trace_link(trace_id):
    """MLflow 3.x UI: the experiment's Traces tab opens the trace drawer for ?selectedEvaluationId=<trace id>."""
    web = (c.mlflow_ui_url() or "") if tracking.uri() else ""
    if trace_id and web and act.experiment_id:
        return f"{web}/#/experiments/{act.experiment_id}/traces?selectedEvaluationId={trace_id}"
    return None


# ---------- model selector ----------
codex_status = llm.status()
model_options = {"mock": "Mock (deterministic)", "codex": "Codex subscription"}
FAILURE_OPTIONS = ["None", "Timeout", "Unsupported citation", "Invalid JSON"]  # Assistant page labels + Invalid JSON
m1, mf, m2 = st.columns([3, 2, 1], vertical_alignment="bottom")
mode = m1.radio("Model", list(model_options), format_func=model_options.get, horizontal=True,
                index=1 if llm.mode() == "codex" and codex_status["ok"] else 0,
                disabled=not codex_status["ok"], key="agent_model_mode")
if not codex_status["ok"]:
    mode = "mock"
    m1.caption(f":gray[Codex unavailable - {codex_status['detail']}. Using the mock.]")
elif mode == "codex":
    m1.caption(":gray[The router and responder call your ChatGPT subscription via `codex exec`; guards, planner, "
               "tools and verifier stay in code.]")
failure = mf.selectbox("Simulate model failure", FAILURE_OPTIONS, key="agent_failure_mode",
                       help="Injected into the next turns without spending a model call (mock and Codex alike).")
mf.caption(":gray[For demonstrating the fallback: the agent shows plain search results, no citations.]")


# ---------- session state: one AgentSession per (Streamlit session, actor, mode) ----------
def reset_chats():
    for key in ("agent_chats", "agent_actions"):
        st.session_state.pop(key, None)


if st.session_state.get("agent_actor") != me:  # demo account changed: start over
    reset_chats()
    st.session_state.agent_actor = me
if m2.button("New conversation", icon=":material/add_comment:", width="stretch", key="agent_new"):
    reset_chats()
chats = st.session_state.setdefault("agent_chats", {})
actions = st.session_state.setdefault("agent_actions", {})  # action_id -> confirm/cancel result (double-click safe)
chat = chats.get((me, mode))
if chat is None or chat["session"].store is not store:  # new, or the demo data was reset (new Store)
    chat = chats[(me, mode)] = {"session": AgentSession(store, me, act, mode=mode), "messages": []}
session, messages = chat["session"], chat["messages"]


# ---------- rendering ----------
def outcome_badge(result):
    colour, label = OUTCOMES.get(result.get("outcome"), ("gray", str(result.get("outcome"))))
    return f":{colour}-badge[{label}]"


def listing_chips(ids):
    chips = []
    for lid in ids or []:
        item = store.listings.get(lid)
        if not item:
            continue
        url = c.source_url(item)
        chip = f":blue-badge[:material/place: {plain(item['title'], 80)}]"
        chips.append(chip + (f" [{plain(c.source_name(item), 60)}]({url})" if url else ""))
    if chips:
        st.markdown("  \n".join(chips))


def evidence(result):
    cited = [rid for rid in result.get("citations") or [] if rid in REVIEW_INDEX]
    if not cited:
        return
    with st.expander(f"Evidence · {len(cited)} cited review(s)", icon=":material/format_quote:"):
        for rid in cited:
            r = REVIEW_INDEX[rid]
            title = store.listings.get(r["listing"], {}).get("title", r["listing"])
            st.markdown(f"> “{plain(r['quote'], 600)}”  \n:gray[{plain(title, 80)} · {r['topic']} · {r['polarity']} · "
                        f"review `{rid}`]")


def how_it_worked(result, key):
    verified = "✓ verified" if result.get("verified") else "✗ not verified"
    with st.expander(f"How the agent worked · {result.get('intent', '?')} · {verified}", icon=":material/account_tree:"):
        nodes = result.get("nodes") or []
        st.markdown("**Node path** " + (" → ".join(f"`{n}`" for n in nodes) if nodes else ":gray[(none reported)]"))
        calls = result.get("tool_calls") or []
        if calls:
            table = pd.DataFrame([{"tool": t.get("tool"), "args": str(t.get("args", {})), "ok": "✓" if t.get("ok") else "✗",
                                   "summary": t.get("summary", ""), "latency_ms": t.get("latency_ms")} for t in calls])
            st.dataframe(table, hide_index=True, width="stretch", key=f"tools-{key}",
                         column_config={"latency_ms": st.column_config.NumberColumn("latency (ms)", format="%.1f")})
        else:
            st.caption("No tool calls this turn (answered by a guard or the router).")
        guard = result.get("guard") or {}
        a, b, g = st.columns(3)
        a.markdown(f"**Verifier** {'✓' if result.get('verified') else '✗'}  \n:gray[revisions: {result.get('revisions', 0)}]")
        b.markdown(f"**Guards**  \n:gray[input: {plain(guard.get('input', '-'), 120)} · output: "
                   f"{plain(guard.get('output', '-'), 120)}]")
        g.markdown(f"**Mode** {result.get('mode', '-')}  \n:gray[model: {plain(result.get('model') or '-', 60)}]")
        if result.get("failure_injected"):
            st.caption(f":orange[Simulated model failure: {plain(result['failure_injected'], 60)} "
                       "(no model call was made for this answer).]")
        if result.get("slots"):
            st.caption("Slots: " + plain(", ".join(f"{k}={v}" for k, v in result["slots"].items() if v not in (None, [], "")),
                                         600))
        tid = result.get("trace_id")
        link = trace_link(tid)
        if link:
            st.markdown(f"MLflow trace [`{tid}`]({link})")
        elif tid:
            st.caption(f"MLflow trace `{tid}` (no MLflow UI address to link to)")
        else:
            st.caption("MLflow tracing is off: this turn was logged to runs/logs/app.log only.")


def fmt_value(value):
    if isinstance(value, (list, tuple)):
        return "  \n".join(f"• {plain(v, 300)}" for v in value) or "-"
    if isinstance(value, dict):
        return plain(", ".join(f"{k}: {v}" for k, v in value.items()), 600)
    return plain(value, 600) if value not in (None, "") else "-"


def action_result_text(res):
    data = (res or {}).get("action_result") or {}
    if data.get("meetup_id") or data.get("meetup"):
        mid = data.get("meetup_id") or data.get("meetup")
        return f"Invitation sent. Meetup `{str(mid)[:12]}` - open it on the Meetups page."
    code = data.get("booking_code") or data.get("code") or data.get("booking")
    if code:
        return f"Booked. Confirmation code `{plain(code, 40)}`."
    return reply_text(res.get("reply") or "Done.")


def hitl_card(pending, key):
    aid = pending["id"]
    kind = {"create_meetup": "Send this invitation?", "book": "Make this booking?"}.get(pending.get("kind"), "Confirm?")
    with st.container(border=True):
        st.markdown(f"**:material/verified_user: {kind}** :gray[· nothing happens until you confirm]")
        for field, value in (pending.get("summary") or {}).items():
            left, right = st.columns([1, 3])
            left.markdown(f"**{plain(str(field).replace('_', ' ').capitalize(), 60)}**")
            right.markdown(fmt_value(value))
        st.caption(f"Confirmation id `{aid[:12]}` - retrying a confirmation never creates a second "
                   f"{'invitation' if pending.get('kind') == 'create_meetup' else 'booking'}.")
        res = actions.get(aid)
        b1, b2 = st.columns(2)
        if b1.button("Confirm", type="primary", key=f"confirm-{aid}", disabled=res is not None, width="stretch"):
            if aid not in actions:  # double-click safe: the Store is idempotent as well
                ok, out = c.guard(lambda: confirm_action(session, aid))
                if ok:
                    actions[aid] = out
                    st.rerun()
        if b2.button("Cancel", key=f"cancel-{aid}", disabled=res is not None, width="stretch"):
            if aid not in actions:
                ok, out = c.guard(lambda: cancel_action(session, aid))
                if ok:
                    actions[aid] = out
                    st.rerun()
        if res is not None:
            if res.get("outcome") == "action_done":
                st.success(action_result_text(res), icon=":material/check_circle:")
                if res.get("action_result"):
                    with st.expander("Action result"):
                        st.json(res["action_result"])
            else:
                st.info("Cancelled - nothing was sent or booked.", icon=":material/block:")
            link = trace_link(res.get("trace_id"))
            if link:
                st.caption(f"[Confirmation trace]({link})")


def render_assistant(result, index):
    st.markdown(outcome_badge(result) + f" :gray[turn {result.get('turn', index)} · {result.get('mode', mode)}]")
    if result.get("outcome") == "refused":
        st.warning(reply_text(result.get("reply")), icon=":material/block:")
    elif result.get("outcome") == "fallback":
        st.warning("The agent could not give a verified answer, so these are regular search results.",
                   icon=":material/report:")
        st.markdown(reply_text(result.get("reply")))
    else:
        st.markdown(reply_text(result.get("reply")))
    listing_chips(result.get("listings"))
    evidence(result)
    if result.get("pending_action"):
        hitl_card(result["pending_action"], index)
    how_it_worked(result, index)


# ---------- starter prompts ----------
if not messages:
    st.caption("Try one of these:")
cols = st.columns(len(STARTERS))
prompt = None
for i, (col, text) in enumerate(zip(cols, STARTERS)):
    if col.button(text, key=f"starter-{i}", help=text, width="stretch"):
        prompt = text
typed = st.chat_input("Ask about outings, reviews, people or your plans")
prompt = typed or prompt

if prompt:
    messages.append({"role": "user", "text": prompt})
    with st.spinner("Asking the model..." if mode == "codex" else "Thinking..."):
        ok, result = c.guard(lambda: run_turn(session, prompt, failure=None if failure == "None" else failure))
    if ok and result:
        messages.append({"role": "assistant", "result": result})

for index, message in enumerate(messages):
    with st.chat_message(message["role"]):
        if message["role"] == "user":
            st.markdown(plain(message["text"], 2000))
        else:
            render_assistant(message["result"], index)

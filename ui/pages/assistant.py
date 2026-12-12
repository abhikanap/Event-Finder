"""Assistant: outing guide with cited reviews, review summaries, and an idempotent invitation draft."""
import re
from uuid import uuid4

import streamlit as st

from event_finder import assistant, llm
from event_finder.fixtures import REVIEWS
from ui import common as c

c.header("Assistant", "A deterministic mock model (or your Codex subscription) behind retrieve, validate and fall back. "
         "Sending always needs your confirmation.")
store, me = c.store(), c.actor()
guide, reviews, invite = st.tabs(["Outing guide", "Review summaries", "Invitation draft"])


def unknowns(item):
    """Unknown facts for a listing: the assistant's list plus a missing rating."""
    gaps = assistant.unknowns(item)
    if item.get("rating") is None:
        gaps.append("no rating")
    return gaps


def plain(text):
    """Model text shown as text: escape Markdown so a reason cannot render links, images or colour tags."""
    return re.sub(r"([\\`*_{}\[\]()<>#+!|:~$-])", r"\\\1", str(text))[:500]


EVIDENCE_COLOURS = {"none": "red", "sparse": "orange", "mixed": "orange", "recurring": "green"}


def fmt_filters(filters):
    shown = {k: v for k, v in filters.items() if v not in (None, [], ())}
    return {k: (str(v) if k in ("start", "end") else v) for k, v in shown.items()} or {"filters": "none"}


with guide:
    question = st.text_input("What would you like to do?", value="A quiet, free place for a Saturday walk in Brooklyn")
    codex_status = llm.status()
    model_options = {"mock": "Mock (deterministic)", "codex": "Codex subscription"}
    m1, m2 = st.columns(2)
    model_mode = m1.radio("Model", list(model_options), format_func=model_options.get, horizontal=True,
                          index=1 if llm.mode() == "codex" and codex_status["ok"] else 0,
                          disabled=not codex_status["ok"], key="model_mode")
    if not codex_status["ok"]:
        model_mode = "mock"
        m1.caption(f":gray[Codex unavailable - {codex_status['detail']}. Using the mock.]")
    elif model_mode == "codex":
        m1.caption(":gray[Sends only the retrieved listings and their reviews to your ChatGPT subscription "
                   "via `codex exec`. Every citation is checked before anything is shown.]")
    failure = m2.selectbox("Simulate model failure", ["None", "Timeout", "Unsupported citation"], key="failure_mode")
    if st.button("Find outings", type="primary"):
        with st.spinner("Asking the model..." if model_mode == "codex" else "Searching..."):
            st.session_state.assist_result = assistant.recommend(store, me, question, c.activity(), failure,
                                                                 mode=model_mode)
    result = st.session_state.get("assist_result")
    if result:
        st.caption("Parsed filters")
        st.json(fmt_filters(result["filters"]), expanded=True)
        if result["outcome"] == "no_matches":
            st.info("No listings match these filters. Try another borough, activity, date or price.")
        elif result["outcome"] == "fallback":
            st.warning("The assistant could not give a supported answer (timeout or invalid citation). "
                       "Showing regular search results instead - no AI summary.", icon=":material/report:")
            if result.get("fallback_reason"):
                st.caption(f":gray[Reason: {plain(result['fallback_reason'])}]")
        if result.get("mode") == "codex" and result["outcome"] != "no_matches":
            st.caption(f":gray[Model: {result.get('model') or 'codex'} (Codex subscription)]")
        evidence_info = result.get("evidence") or {}
        reasons = (result.get("reasons") or {}) if result["outcome"] == "recommended" else {}
        for item in result["rows"]:
            c.listing_card(item, "assist", store.favorites(me))
            info = evidence_info.get(item["id"]) or assistant.evidence_level(item["id"])
            badge = assistant.evidence_badge(info)
            st.markdown(f":{EVIDENCE_COLOURS[info['level']]}-badge[{badge}] "
                        f":gray[{info['review_count']} review(s) available]")
            if reasons.get(item["id"]):
                st.markdown(f":blue[:material/auto_awesome:] {plain(reasons[item['id']])}")
            if result["outcome"] == "recommended":
                quotes = REVIEWS.get(item["id"], [])
                if quotes:
                    for review_id, topic, polarity, quote in quotes:
                        st.markdown(f"> “{quote}”  \n:gray[{topic} · {polarity} · review `{review_id}`]")
                else:
                    st.caption(":orange[No reviews yet - this suggestion rests on listing facts only, not on evidence.]")
            gaps = unknowns(item)
            if gaps:
                st.caption("Unknown: " + ", ".join(gaps))

with reviews:
    ids = list(store.listings)
    pick = st.selectbox("Listing", ids, format_func=lambda k: store.listings[k]["title"])
    count = len(REVIEWS.get(pick, []))
    st.metric("Reviews available", count)
    themes = assistant.evidence(pick)
    if not themes:
        st.info("No reviews available for this listing.")
    elif count < 3:
        st.caption(":orange[Sparse evidence - treat themes as individual opinions.]")
    for theme in themes:
        colour = {"Recurring": "green", "Mixed": "orange", "Single review": "gray"}[theme["pattern"]]
        with st.container(border=True):
            st.markdown(f"**{theme['topic']}** · :{colour}[{theme['pattern']}] · {len(theme['sources'])} review(s)")
            for source in theme["sources"]:
                st.markdown(f"- “{source['quote']}” :gray[({source['sentiment']}, `{source['id']}`)]")

with invite:
    friends = c.connections()
    if not friends:
        st.info("Drafts need a mutual connection. Connect with someone on the People page first.")
    else:
        names = {p["id"]: p["name"] for p in friends}
        current = {k: v for k, v in store.listings.items() if not c.is_past(v)}
        favorites = store.favorites(me)
        order = sorted(current, key=lambda k: (k not in favorites, current[k]["title"]))
        a, b = st.columns(2)
        other = a.selectbox("Connection", list(names), format_func=names.get, key="draft_other")
        listing_id = b.selectbox("Listing", order, format_func=lambda k: current[k]["title"], key="draft_listing")
        if st.button("Draft invitation"):
            ok, draft = c.guard(lambda: assistant.invitation_draft(store, me, other, current[listing_id], c.activity()))
            if ok:
                st.session_state.invite_draft = {**draft, "listing": listing_id, "recipient": other}
                st.session_state.invite_aid = uuid4().hex
        draft = st.session_state.get("invite_draft")
        if draft:
            st.divider()
            st.caption("Review and edit before sending. "
                       + ("Times use shared availability windows." if draft["has_overlap"]
                          else "No shared availability windows - default suggestions shown."))
            recipient = st.selectbox("Recipient", list(names), index=list(names).index(draft["recipient"])
                                     if draft["recipient"] in names else 0, format_func=names.get, key="draft_recipient")
            title = st.text_input("Title", value=draft["title"], key="draft_title")
            message = st.text_area("Message", value=draft["message"], key="draft_message")
            starts = c.time_editor("draft", draft["choices"])
            aid = st.session_state.invite_aid
            st.caption(f"Confirmation id `{aid[:12]}` - retrying the same confirmed send never creates a second invitation.")
            s1, s2 = st.columns(2)
            if s1.button("Confirm and send", type="primary"):
                ok, meetup_id = c.act("send_invitation", lambda: store.create_meetup(
                    me, draft["listing"], title, message, [recipient], starts, action_id=aid),
                    {"listing": draft["listing"], "options": len(starts)})
                if ok:
                    st.success(f"Sent. Meetup `{meetup_id[:12]}` - open it on the Meetups page. "
                               "Click again to see that a retry returns the same meetup.")
            if s2.button("Start a new draft"):
                for key in ("invite_draft", "invite_aid"):
                    st.session_state.pop(key, None)
                st.rerun()

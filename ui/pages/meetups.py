"""Meetup planning: create a poll, private planning page, votes, confirmation, RSVP, export and booking."""
from uuid import uuid4

import pandas as pd
import streamlit as st

from event_finder import assistant
from event_finder.calendar import meetup_ics
from ui import common as c


c.header("Meetups", "Private planning pages: only the organizer and invitees can open them.")
store, me = c.store(), c.actor()
if "next_mode" in st.session_state:
    st.session_state.meetup_mode = st.session_state.pop("next_mode")
st.session_state.setdefault("meetup_mode", "My meetups")
mode = st.segmented_control("View", ["My meetups", "Plan a meetup"], key="meetup_mode")


def plan():
    current = {k: v for k, v in store.listings.items() if not c.is_past(v)}
    favorites = store.favorites(me)
    order = sorted(current, key=lambda k: (k not in favorites, current[k]["title"]))
    preset = st.session_state.get("meetup_listing")
    listing_id = st.selectbox("Public place or event", order, index=order.index(preset) if preset in order else 0,
                              format_func=lambda k: ("★ " if k in favorites else "") + current[k]["title"])
    listing = current[listing_id]
    if listing.get("starts"):
        st.info(f"Event starts {c.fmt_time(listing['starts'])}. Meeting times must be at or before the start.")
    friends = c.connections()
    if not friends:
        st.warning("You need a mutual connection to invite. Connect on the People page first.")
        return
    names = {p["id"]: p["name"] for p in friends}
    invitees = st.multiselect("Invite connections", list(names), format_func=names.get)
    windows = None
    for person in invitees:
        ok, shared = c.guard(lambda: store.suggested_windows(me, person))
        if ok:
            windows = set(shared) if windows is None else windows & set(shared)
    windows = sorted(windows or [])
    if invitees:
        st.caption("Shared windows: " + (", ".join(windows) if windows else "none shared - default suggestions shown"))
    suggestions = assistant.next_options(store, listing, windows)
    title = st.text_input("Title", value=listing["title"], key=f"title-{listing_id}")
    message = st.text_area("Message", value=f"Want to meet at {listing['address']}? Vote for every time that works.",
                           key=f"msg-{listing_id}")
    st.markdown("**Proposed times (2 or 3, New York time)**")
    starts = c.time_editor(f"plan-{listing_id}", suggestions)
    aid = st.session_state.setdefault("create_aid", uuid4().hex)
    if st.button("Create meetup and send invitations", type="primary", key="create_meetup"):
        ok, meetup_id = c.act("create_meetup", lambda: store.create_meetup(
            me, listing_id, title, message, invitees, starts, action_id=aid),
            {"listing": listing_id, "invitees": len(invitees), "options": len(starts)})
        if ok:
            st.session_state.pop("create_aid", None)
            st.session_state.pop("meetup_listing", None)
            st.session_state.open_meetup = meetup_id
            st.session_state.next_mode = "My meetups"
            c.done("Meetup created. Invitees can now vote.")


def detail(meetup_id):
    ok, m = c.guard(lambda: store.meetup(me, meetup_id))
    if not ok:
        return
    listing = store.listings.get(m["listing"], {"title": m["listing"], "address": "", "borough": ""})
    organizer = m["organizer"] == me
    invite = m["invitation"]
    st.subheader(m["title"])
    badge = {"polling": ":blue[Polling]", "confirmed": ":green[Confirmed]", "cancelled": ":red[Cancelled]"}[m["state"]]
    st.markdown(f"{badge} · organized by **{store.profile(m['organizer'])['name']}**"
                f"{' (you)' if organizer else ''} · {listing['title']}, {listing.get('address', '')}")
    if listing.get("starts"):
        st.caption(f"Event starts {c.fmt_time(listing['starts'])}")
    st.write(m["message"])
    if m["state"] == "cancelled":
        st.error("The organizer cancelled this meetup.")
    if m["state"] == "confirmed":
        st.success(f"Confirmed for {c.fmt_time(m['selected'])} at {listing.get('address', '')} ({listing.get('borough', '')}).")

    top = max((o["votes"] for o in m["options"]), default=0)
    st.dataframe(pd.DataFrame([{"Time (ET)": c.fmt_time(o["starts"]), "Votes": o["votes"],
                                "Leading": "yes" if top and o["votes"] == top else "",
                                "Selected": "yes" if o["starts"] == m["selected"] else ""} for o in m["options"]]),
                 hide_index=True, width="stretch")
    st.dataframe(pd.DataFrame(m["invites"]).rename(columns={"name": "Invitee", "response": "Response", "rsvp": "RSVP"}),
                 hide_index=True, width="stretch")

    if invite and m["state"] != "cancelled":
        st.markdown(f"**Your invitation:** {invite['response']}")
        a, b = st.columns(2)
        if a.button("Accept", key="accept", disabled=invite["response"] == "Accepted"):
            if c.act("respond", lambda: store.respond(me, meetup_id, "Accepted"), {"meetup": meetup_id})[0]:
                c.done("Invitation accepted.")
        if b.button("Decline", key="decline", disabled=invite["response"] == "Declined"):
            if c.act("respond", lambda: store.respond(me, meetup_id, "Declined"), {"meetup": meetup_id})[0]:
                c.done("Invitation declined.")
        if invite["response"] == "Accepted" and m["state"] == "polling":
            labels = {o["starts"]: c.fmt_time(o["starts"]) for o in m["options"]}
            picks = st.multiselect("Vote for every time that works", list(labels), default=m["ballot"],
                                   format_func=labels.get)
            if st.button("Save vote", type="primary", key="save_vote"):
                if c.act("vote", lambda: store.vote(me, meetup_id, picks), {"meetup": meetup_id, "count": len(picks)})[0]:
                    c.done("Vote saved. You can change it while the poll is open.")
        if invite["response"] == "Accepted" and m["state"] == "confirmed":
            choices = ["Going", "Maybe", "Can't go"]
            pick = st.radio("RSVP (attendance intent, separate from your vote)", choices, horizontal=True,
                            index=choices.index(invite["rsvp"]) if invite["rsvp"] in choices else 0)
            if st.button("Save RSVP", type="primary", key="save_rsvp"):
                if c.act("rsvp", lambda: store.rsvp(me, meetup_id, pick), {"meetup": meetup_id})[0]:
                    c.done(f"RSVP saved: {pick}.")

    if organizer and m["state"] == "polling":
        now = store.clock()
        future = [o for o in m["options"] if c.local(o["starts"]) > now]
        if future:
            label = {o["starts"]: f"{c.fmt_time(o['starts'])} - {o['votes']} vote(s)"
                     + (" (tie)" if top and o["votes"] == top and sum(x["votes"] == top for x in future) > 1 else "")
                     for o in future}
            pick = st.radio("Confirm one time", list(label), format_func=label.get)
            if st.button("Confirm time", type="primary", key="confirm_time"):
                if c.act("confirm", lambda: store.confirm(me, meetup_id, pick), {"meetup": meetup_id})[0]:
                    c.done("Time confirmed. Voting is closed.")
    if organizer and m["state"] != "cancelled":
        with st.expander("Cancel meetup"):
            sure = st.checkbox("Yes, cancel and notify invitees")
            if st.button("Cancel meetup", disabled=not sure):
                if c.act("cancel", lambda: store.cancel(me, meetup_id), {"meetup": meetup_id})[0]:
                    c.done("Meetup cancelled.")

    participant = organizer or (invite and invite["response"] == "Accepted")
    if m["selected"] and participant:
        st.download_button("Export to calendar (.ics)", meetup_ics(m, listing, now=store.clock()),
                           file_name=f"meetup-{meetup_id[:8]}.ics", mime="text/calendar", icon=":material/calendar_add_on:")

    terms = store.booking_terms(m["listing"])
    if terms and organizer and m["state"] == "confirmed":
        st.markdown("#### Simulated reservation")
        if m["booking"]:
            st.success(f"Reserved for {m['booking']['party']} · confirmation {m['booking']['id']} (simulated).")
        else:
            accepted = sum(i["response"] == "Accepted" for i in m["invites"])
            max_party = terms["max_party"]
            party = st.number_input("Party size", min_value=1, max_value=max_party, value=min(max_party, accepted + 1))
            st.table(pd.DataFrame({"Detail": ["Venue", "Time", "Party size", "Total price", "Provider", "Cancellation"],
                                   "Value": [f"{listing['title']}, {listing['address']}", c.fmt_time(m["selected"]),
                                             str(party), c.price_label(store.booking_total(m["listing"], int(party))),
                                             terms["provider"], terms["cancellation"]]}))
            sure = st.checkbox("I confirm this exact reservation")
            if st.button("Book (simulated)", disabled=not sure, type="primary"):
                ok, code = c.act("book", lambda: store.book(me, meetup_id, int(party)), {"meetup": meetup_id, "party": int(party)})
                if ok:
                    c.done(f"Reservation confirmed: {code} (simulated, no charge).")


def browse():
    rows = store.meetups(me)
    linked = st.query_params.get("meetup")
    options = [r["id"] for r in rows]
    titles = {r["id"]: f"{r['title']} · {r['state']}" + (" · organizer" if r["organizer"] == me else "") for r in rows}
    if rows:
        default = st.session_state.get("open_meetup")
        pick = st.selectbox("Your meetups", options, index=options.index(default) if default in options else 0,
                            format_func=titles.get)
    else:
        pick = None
        st.info("No meetups yet. Start one from Favorites or 'Plan a meetup'.")
    direct = st.text_input("Or open by meetup ID (direct link test)", value=linked or "",
                           help="Access is checked by the store even for direct links.")
    target = direct.strip() or pick
    if target:
        st.session_state.open_meetup = target if target in options else st.session_state.get("open_meetup")
        st.divider()
        detail(target)


if mode == "Plan a meetup":
    plan()
else:
    browse()

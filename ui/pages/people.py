"""People suggestions with plain-language reasons; mutual opt-in connections; blocking."""
import streamlit as st

from ui import common as c


def reason(person):
    parts = []
    if person["shared"]:
        parts.append("like " + " and ".join(i.lower() for i in person["shared"]))
    if person["boroughs"]:
        parts.append(("are in " if not parts else "in ") + " and ".join(person["boroughs"]))
    text = "You both " + " ".join(parts) + "." if parts else "No shared interests or boroughs yet."
    if person["score"][2]:
        text += " You also share a usual time window."
    return text


c.header("People", "Ranked by shared interests, then boroughs, then overlapping availability.")
people = c.store().people(c.actor())
if not people:
    st.info("No discoverable people right now.")
for person in people:
    with st.container(border=True):
        left, mid, right = st.columns([4, 1.3, 1])
        left.markdown(f"**{person['name']}**  \n{person['bio']}")
        left.caption(reason(person))
        state = person["state"]
        with mid:
            if state in ("Connect", "Accept request"):
                if st.button("Accept" if state == "Accept request" else "Connect", key=f"conn-{person['id']}", type="primary"):
                    ok, result = c.act("connect", lambda: c.store().connect(c.actor(), person["id"]), {"other": person["id"]})
                    if ok:
                        c.done(f"{person['name']}: {result}")
            else:
                st.button(state, key=f"conn-{person['id']}", disabled=True)
        with right:
            if st.button("Block", key=f"block-{person['id']}", icon=":material/block:"):
                ok, _ = c.act("block", lambda: c.store().block(c.actor(), person["id"]), {"other": person["id"]})
                if ok:
                    c.done(f"Blocked {person['name']}. They no longer appear or see your meetups.")
st.caption("Switch the demo account in the sidebar to accept a request as the other person.")

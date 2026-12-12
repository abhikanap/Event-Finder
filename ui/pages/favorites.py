"""Private favorites list; past events are labelled and cannot start a meetup."""
import streamlit as st

from ui import common as c

c.header("Favorites", "Your saved listings are private. Start a meetup from any current listing.")
saved = c.store().favorites(c.actor())
items = [c.store().listings[key] for key in sorted(saved) if key in c.store().listings]
if not items:
    st.info("Nothing saved yet. Save listings from Discover.")
for item in sorted(items, key=c.is_past):
    c.listing_card(item, "fav", saved)
    if c.is_past(item):
        st.caption(":orange[Past event - kept for reference, not available for meetups.]")
    elif st.button("Start meetup", key=f"start-{item['id']}", icon=":material/event_available:"):
        st.session_state.meetup_listing = item["id"]
        st.session_state.next_mode = "Plan a meetup"
        st.switch_page(c.PAGE_PATHS["meetups"])

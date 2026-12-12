"""Profile and onboarding: short questionnaire, optional fields skippable."""
import streamlit as st

from event_finder.fixtures import BOROUGHS, INTERESTS, WINDOWS
from ui import common as c

c.header("Your profile", "Borough preferences are enough to browse. Everything else is optional and editable.")
me = c.store().profile(c.actor())
with st.form("profile"):
    name = st.text_input("Display name (required)", value=me["name"])
    boroughs = st.multiselect("Preferred boroughs", BOROUGHS, default=[b for b in me["boroughs"] if b in BOROUGHS])
    interests = st.multiselect("Interests (optional)", INTERESTS, default=[i for i in me["interests"] if i in INTERESTS])
    availability = st.multiselect("Usual availability (optional)", WINDOWS,
                                  default=[w for w in me["availability"] if w in WINDOWS])
    set_budget = st.checkbox("Set a typical budget", value=me["budget"] is not None)
    budget = st.number_input("Typical budget per outing (USD)", min_value=0, max_value=500, step=5,
                             value=int(me["budget"] or 20))
    st.divider()
    discoverable = st.toggle("Appear in people discovery", value=bool(me["discoverable"]))
    schedule_share = st.toggle("Use my availability to suggest meetup times (never shown in full)",
                               value=bool(me["schedule_share"]))
    if st.form_submit_button("Save profile", type="primary"):
        ok, _ = c.act("save_profile", lambda: c.store().save_profile(
            c.actor(), name, boroughs, interests, availability, int(budget) if set_budget else None,
            int(discoverable), int(schedule_share)), {"fields": ["name", "boroughs", "interests", "availability"]})
        if ok:
            c.done("Profile saved.")
st.caption("Favorites and exact availability stay private. People suggestions only use what both people chose to share.")

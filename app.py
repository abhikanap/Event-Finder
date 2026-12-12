"""Event Finder - Streamlit entry point. Run: .venv/bin/python -m streamlit run app.py"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import streamlit as st  # noqa: E402

st.set_page_config(page_title="Event Finder", page_icon="🗽", layout="wide")

from ui import common  # noqa: E402

store = common.store()
common.activity()

with st.sidebar:
    st.markdown("### 🗽 Event Finder")
    st.caption("Local demo · synthetic NYC listings · times in America/New_York")
    names = common.profiles()
    current = common.actor()
    if current not in names:
        current = st.session_state.actor = next(iter(names), "alex")
    chosen = st.selectbox("Demo account", list(names), index=list(names).index(current),
                          format_func=lambda key: f"{names[key]} ({key})")
    if chosen != current:
        st.session_state.actor = chosen
        for key in common.DRAFT_KEYS:
            st.session_state.pop(key, None)
        st.rerun()
    if st.button("Reset demo data", icon=":material/restart_alt:", width="stretch"):
        common.reset_demo_data()
        common.done("Demo data reset to the seeded state.")
    st.divider()
    uri = os.getenv("MLFLOW_TRACKING_URI", "").strip()
    if uri:
        web = common.mlflow_ui_url()
        st.markdown(f"MLflow tracing: **on**  \n[{web}]({web})" if web else f"MLflow tracing: **on** (`{uri}`)")
    else:
        st.caption("MLflow tracing: off (set MLFLOW_TRACKING_URI to enable). Logs go to runs/logs/app.log.")

pages = {
    "Explore": [
        st.Page(common.PAGE_PATHS["discover"], title="Discover", icon=":material/explore:", default=True),
        st.Page("ui/pages/agent.py", title="Agent", icon=":material/smart_toy:"),
        st.Page(common.PAGE_PATHS["favorites"], title="Favorites", icon=":material/favorite:"),
        st.Page(common.PAGE_PATHS["assistant"], title="Assistant", icon=":material/auto_awesome:"),
    ],
    "Social": [
        st.Page(common.PAGE_PATHS["people"], title="People", icon=":material/group:"),
        st.Page(common.PAGE_PATHS["meetups"], title="Meetups", icon=":material/event:"),
    ],
    "Account": [
        st.Page(common.PAGE_PATHS["profile"], title="Profile", icon=":material/person:"),
        st.Page(common.PAGE_PATHS["observability"], title="Observability", icon=":material/monitoring:"),
    ],
}
st.navigation(pages).run()

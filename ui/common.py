"""Session objects, action wrapper and formatting helpers shared by every page."""
import os
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import streamlit as st

from event_finder import tracking
from event_finder.fixtures import NY, upcoming_saturday
from event_finder.store import RuleError, Store

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = Path(os.getenv("EVENT_FINDER_DB", ROOT / "runs" / "event_finder.db"))
DRAFT_KEYS = ("assist_result", "invite_draft", "invite_aid", "create_aid", "meetup_listing", "open_meetup")
PAGE_PATHS = {
    "profile": "ui/pages/profile.py", "discover": "ui/pages/discover.py", "favorites": "ui/pages/favorites.py",
    "people": "ui/pages/people.py", "meetups": "ui/pages/meetups.py", "assistant": "ui/pages/assistant.py",
    "observability": "ui/pages/observability.py",
}


# ---------- session objects ----------
def store() -> Store:
    # Rebuild a Store left in session state by an older version of the class (code reloaded mid-session).
    if not isinstance(st.session_state.get("store"), Store) or not hasattr(st.session_state.store, "profiles"):
        st.session_state.store = Store(DB_PATH)
    return st.session_state.store


def activity() -> tracking.Activity:
    if "activity" not in st.session_state:
        st.session_state.activity = tracking.Activity("streamlit")
    return st.session_state.activity


def actor() -> str:
    return st.session_state.setdefault("actor", "alex")


def profiles():
    """{profile id: display name}, ordered by name (for the sidebar account switcher)."""
    return {row["id"]: row["name"] for row in store().profiles()}


def reset_demo_data():
    """Clear every table and re-seed (Store.reset), then rebuild the Store so the listing catalogue is current."""
    store().reset()
    st.session_state.store = Store(DB_PATH)
    for key in DRAFT_KEYS:
        st.session_state.pop(key, None)


# ---------- actions ----------
def act(name, function, inputs=None):
    """Run a user action through tracking; show a warning for rule violations. Returns (ok, result)."""
    try:
        return True, activity().action(name, function, {"actor": actor(), **(inputs or {})})
    except RuleError as exc:
        st.warning(str(exc))
        return False, None


def guard(function):
    """Run a call that already records its own activity (assistant helpers); show rule violations."""
    try:
        return True, function()
    except RuleError as exc:
        st.warning(str(exc))
        return False, None


def done(message):
    st.session_state.flash = message
    st.rerun()


def show_flash():
    message = st.session_state.pop("flash", None)
    if message:
        st.success(message)


def header(title, caption):
    st.title(title)
    st.caption(caption)
    show_flash()


# ---------- formatting ----------
def local(value):
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    return moment.astimezone(NY)


def fmt_time(value):
    if not value:
        return "No fixed schedule"
    return local(value).strftime("%a %b %-d, %-I:%M %p ET")


def price_label(price):
    return "Price unknown" if price is None else "Free" if price == 0 else f"${price:g}"


def source_name(item):
    return item.get("source") or item.get("source_name") or "Event Finder demo seed"


def source_url(item):
    return item.get("source_url") or item.get("url")


def is_past(item):
    return bool(item.get("starts")) and item["starts"] <= store().clock()


def listing_card(item, key_prefix, favorites=None, show_favorite=True):
    with st.container(border=True):
        top, right = st.columns([4, 1], vertical_alignment="center")
        with top:
            st.markdown(f"**{item['title']}**  \n:gray[{item['kind']} · {item['activity']} · {item['borough']}]")
        if show_favorite and favorites is not None:
            saved = item["id"] in favorites
            with right:
                if st.button("Unsave" if saved else "Save", key=f"{key_prefix}-fav-{item['id']}",
                             icon=":material/favorite:" if saved else ":material/favorite_border:",
                             width="stretch"):
                    ok, _ = act("unsave_favorite" if saved else "save_favorite",
                                lambda: store().favorite(actor(), item["id"], save=not saved), {"listing": item["id"]})
                    if ok:
                        done(("Removed " if saved else "Saved ") + item["title"])
        if item.get("starts"):
            label = "Past event" if is_past(item) else "Starts"
            st.write(f"{label}: {fmt_time(item['starts'])}")
        st.write(f"{item.get('address', '')} · {price_label(item.get('price'))}")
        if item.get("detail"):
            st.caption(item["detail"])
        photo = item.get("photo") or item.get("photo_url")
        if photo:
            st.image(photo, width=320, caption=item.get("photo_credit") or f"Photo: {source_name(item)}")
        meta = []
        if item.get("rating") is not None:
            meta.append(f"Rating {item['rating']} (via {item.get('rating_source') or source_name(item)})")
        else:
            meta.append("No rating available")
        url = source_url(item)
        meta.append(f"Source: [{source_name(item)}]({url})" if url else f"Source: {source_name(item)}")
        st.caption(" · ".join(meta))
        if item.get("access"):
            st.caption(f"Accessibility (according to {source_name(item)}): {item['access']}")
        else:
            st.caption("Accessibility: not reported by the source.")


def time_editor(key, defaults, count=3):
    """Editable proposed times in New York time. Returns UTC ISO strings for the included rows."""
    saturday = upcoming_saturday(store().clock())
    fallback = [datetime.combine(saturday, time(10 + i), NY) for i in range(count)]
    seeds = [local(value) for value in defaults][:count]
    seeds += fallback[len(seeds):]
    tag = f"{key}-{abs(hash(tuple(defaults))) % 10**8}"
    chosen = []
    for index, seed in enumerate(seeds):
        c1, c2, c3 = st.columns([1, 2, 2])
        include = c1.checkbox(f"Time {index + 1}", value=index < max(len(defaults), 2), key=f"{tag}-inc-{index}")
        day = c2.date_input("Date", value=seed.date(), key=f"{tag}-d-{index}", label_visibility="collapsed")
        clock = c3.time_input("Time (ET)", value=seed.time(), step=timedelta(minutes=15), key=f"{tag}-t-{index}",
                              label_visibility="collapsed")
        if include:
            chosen.append(datetime.combine(day, clock, NY).astimezone(timezone.utc).isoformat())
    return chosen


def mlflow_ui_url():
    """Browser address of the MLflow UI, or None when there is none to link to.

    EVENT_FINDER_MLFLOW_PUBLIC_URL wins (e.g. docker compose traces to http://mlflow:5000 inside the network, but the
    browser opens http://localhost:5058); otherwise MLFLOW_TRACKING_URI when it is http(s); sqlite/empty -> None.
    Tracing itself always uses MLFLOW_TRACKING_URI.
    """
    for value in (os.getenv("EVENT_FINDER_MLFLOW_PUBLIC_URL", ""), tracking.uri()):
        value = value.strip()
        if value.startswith(("http://", "https://")):
            return value.rstrip("/")
    return None


def connections():
    return [p for p in store().people(actor()) if p["state"] == "Connected"]

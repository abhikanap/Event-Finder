"""Streamlit UI tests with streamlit.testing.v1.AppTest (no browser, no server).

One fresh AppTest session per persona: switching the sidebar account selectbox inside AppTest is not reliable, so the
persona is set in session_state before the first run. All sessions share one temp database (EVENT_FINDER_DB is set
before ui.common is imported, because it reads the path at import time).
"""
import os
import tempfile
from pathlib import Path

import pytest

UI_TMP = Path(tempfile.mkdtemp(prefix="event-finder-ui-test-"))
os.environ["EVENT_FINDER_DB"] = str(UI_TMP / "ui.db")

from streamlit.testing.v1 import AppTest  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PAGES = ["discover", "agent", "favorites", "assistant", "people", "meetups", "profile", "observability"]


def session(actor, page=None):
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30)
    at.session_state["actor"] = actor
    at.run()
    if page:
        at.switch_page(f"ui/pages/{page}.py").run()
    no_exception(at, f"{actor} opens {page or 'home'}")
    return at


def no_exception(at, label):
    assert not at.exception, (label, [e.value for e in at.exception])


def button(at, label):
    return next(b for b in at.button if b.label == label)


@pytest.mark.parametrize("page", PAGES)
def test_page_loads_for_alex(page):
    at = session("alex", page)
    assert at.title or at.header or at.subheader or at.markdown, f"{page} rendered nothing"


def test_end_to_end_meetup_flow():
    # 1. alex requests a connection, maya accepts -> mutual connection
    alex = session("alex", "people")
    alex.button(key="conn-maya").click().run()
    no_exception(alex, "alex connects")
    maya = session("maya", "people")
    maya.button(key="conn-alex").click().run()
    no_exception(maya, "maya accepts")
    store = maya.session_state["store"]
    assert any(p["id"] == "alex" and p["state"] == "Connected" for p in store.people("maya"))

    # 2. alex plans a meetup with maya and exactly two proposed times
    alex = session("alex", "meetups")
    alex.session_state["meetup_mode"] = "Plan a meetup"
    alex.run()
    alex.multiselect[0].set_value(["maya"]).run()
    for box in alex.checkbox:
        if box.label == "Time 3" and box.value:
            box.uncheck()
    alex.run()
    alex.button(key="create_meetup").click().run()
    no_exception(alex, "alex creates the meetup")
    mid = alex.session_state["open_meetup"]
    store = alex.session_state["store"]
    times = [o["starts"] for o in store.meetup("alex", mid)["options"]]
    assert len(times) == 2

    # 3. maya accepts the invitation and votes for the first time
    maya = session("maya", "meetups")
    maya.session_state["open_meetup"] = mid
    maya.run()
    maya.button(key="accept").click().run()
    no_exception(maya, "maya accepts the invitation")
    maya.multiselect[0].set_value(times[:1]).run()
    maya.button(key="save_vote").click().run()
    no_exception(maya, "maya votes")

    # 4. alex confirms, and an .ics download is offered
    alex = session("alex", "meetups")
    alex.session_state["open_meetup"] = mid
    alex.run()
    alex.button(key="confirm_time").click().run()
    no_exception(alex, "alex confirms")
    meetup = store.meetup("alex", mid)
    assert meetup["state"] == "confirmed" and meetup["selected"] == times[0]
    assert len(alex.get("download_button")) == 1

    # 5. maya RSVPs
    maya = session("maya", "meetups")
    maya.session_state["open_meetup"] = mid
    maya.run()
    maya.button(key="save_rsvp").click().run()
    no_exception(maya, "maya RSVPs")

    # 6. sam opens the meetup by direct link and is refused by the store
    sam = session("sam", "meetups")
    sam.text_input[0].set_value(mid).run()
    no_exception(sam, "sam direct link")
    assert any("unavailable" in w.value for w in sam.warning), [w.value for w in sam.warning]
    assert not any(s.value == meetup["title"] for s in sam.subheader)

    # 7. assistant with an injected Timeout shows the fallback
    asst = session("alex", "assistant")
    asst.selectbox(key="failure_mode").set_value("Timeout").run()
    button(asst, "Find outings").click().run()
    no_exception(asst, "assistant timeout")
    assert any("could not give a supported answer" in w.value for w in asst.warning)

    # 8. a drafted invitation sent twice (a retry) creates exactly one meetup
    asst = session("alex", "assistant")
    asst.selectbox(key="draft_other").set_value("maya").run()
    asst.selectbox(key="draft_listing").set_value("music").run()
    button(asst, "Draft invitation").click().run()
    no_exception(asst, "draft")
    before = len(store.meetups("alex"))
    for _ in range(2):
        button(asst, "Confirm and send").click().run()
        no_exception(asst, "send")
    assert len(store.meetups("alex")) - before == 1

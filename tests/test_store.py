"""Rules in event_finder/store.py, against a fresh temp database and the fixed scenario clock."""
from datetime import datetime, timedelta, timezone

import pytest

from event_finder.assistant import next_options
from event_finder.fixtures import NY, listing_catalog, upcoming_saturday
from event_finder.store import RuleError, Store
from scenarios.catalog import FIXED_NOW


def test_seeded_people_and_stable_listings(store):
    for person in ("alex", "maya", "jordan", "sam"):
        assert store.profile(person)["discoverable"] == 1
    for listing in ("park", "market", "books", "art", "river", "garden", "water", "music"):
        assert listing in store.listings
    with pytest.raises(RuleError):
        store.profile("nobody")


def test_search_filters(store):
    brooklyn = store.search(boroughs=["Brooklyn"])
    assert brooklyn and all(row["borough"] == "Brooklyn" for row in brooklyn)
    events = store.search(kind="Event")
    assert events and all(row["kind"] == "Event" for row in events)
    walks = store.search(activities=["Walking"])
    assert {"park", "garden", "water"} <= {row["id"] for row in walks}


def test_search_puts_events_first_and_hides_past_events(store):
    rows = store.search()
    kinds = [row["kind"] for row in rows]
    assert kinds == sorted(kinds, key=lambda kind: kind != "Event")
    assert all(row["starts"] is None or row["starts"] > FIXED_NOW for row in rows)


def test_search_date_window(store):
    saturday = upcoming_saturday(FIXED_NOW)
    rows = store.search(kind="Event", start=saturday, end=saturday)
    assert rows and all(row["starts"].astimezone(NY).date() == saturday for row in rows)
    assert "market" in {row["id"] for row in rows}
    assert "music" not in {row["id"] for row in rows}  # Sunday


def test_price_limit_excludes_unknown_prices(store):
    assert store.listings["books"]["price"] is None
    assert "books" in {row["id"] for row in store.search()}
    for limit in (0, 10, 1000):
        rows = store.search(max_price=limit)
        assert all(row["price"] is not None and row["price"] <= limit for row in rows)


def test_favorites_persist_across_store_instances(tmp_path):
    path = tmp_path / "fav.db"
    Store(path, now=lambda: FIXED_NOW).favorite("maya", "park")
    assert "park" in Store(path, now=lambda: FIXED_NOW).favorites("maya")


def test_save_profile_validation(store):
    with pytest.raises(RuleError):
        store.save_profile("alex", "  ", ["Brooklyn"], [], [], None, 1, 1)
    store.save_profile("alex", " Alex R ", ["Queens"], ["Art"], [], 20, 1, 0)
    profile = store.profile("alex")
    assert (profile["name"], profile["boroughs"], profile["budget"], profile["schedule_share"]) == ("Alex R", ["Queens"], 20, 0)


def test_people_reason_and_states(store):
    view = {row["id"]: row for row in store.people("alex")}
    assert "alex" not in view
    assert set(view["maya"]["shared"]) >= {"Walking", "Books"} and "Brooklyn" in view["maya"]["boroughs"]
    assert view["maya"]["state"] == "Connect"
    store.connect("alex", "maya")
    assert {r["id"]: r["state"] for r in store.people("alex")}["maya"] == "Requested"
    assert {r["id"]: r["state"] for r in store.people("maya")}["alex"] == "Accept request"
    store.connect("maya", "alex")
    assert {r["id"]: r["state"] for r in store.people("alex")}["maya"] == "Connected"


def test_people_ranked_by_score(store):
    scores = [row["score"] for row in store.people("alex")]
    assert scores == sorted(scores, reverse=True)


def test_connected_non_discoverable_stays_visible(connected):
    maya = connected.profile("maya")
    connected.save_profile("maya", maya["name"], maya["boroughs"], maya["interests"], maya["availability"], None, 0, 1)
    assert "maya" in {row["id"] for row in connected.people("alex")}
    assert "maya" not in {row["id"] for row in connected.people("jordan")}


def test_connect_rules(store):
    with pytest.raises(RuleError):
        store.connect("alex", "alex")
    store.block("maya", "alex")
    with pytest.raises(RuleError):
        store.connect("alex", "maya")


def test_block_breaks_existing_connection(connected):
    connected.block("maya", "alex")
    with pytest.raises(RuleError):
        connected.suggested_windows("alex", "maya")


def test_suggested_windows_respect_schedule_sharing(connected):
    assert connected.suggested_windows("alex", "maya") == ["Weekend mornings"]
    maya = connected.profile("maya")
    connected.save_profile("maya", maya["name"], maya["boroughs"], maya["interests"], maya["availability"], None, 1, 0)
    assert connected.suggested_windows("alex", "maya") == []


def _times(store, listing="park"):
    return next_options(store, store.listings[listing])


def test_create_meetup_validation(connected):
    times = _times(connected)
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "park", "", "", ["maya"], times[:2])
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "park", "Walk", "", [], times[:2])
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "park", "Walk", "", ["maya"], times[:1] * 2)  # duplicates collapse to one
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "park", "Walk", "", ["jordan"], times[:2])  # not connected
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "no-such-listing", "Walk", "", ["maya"], times[:2])
    naive = [datetime(2026, 12, 12, 10).isoformat(), datetime(2026, 12, 12, 11).isoformat()]
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "park", "Walk", "", ["maya"], naive)
    past = [(FIXED_NOW - timedelta(hours=h)).isoformat() for h in (1, 2)]
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "park", "Walk", "", ["maya"], past)


def test_event_times_must_not_be_after_start(connected):
    starts = connected.listings["music"]["starts"]
    late = [starts.isoformat(), (starts + timedelta(hours=1)).isoformat()]
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "music", "Set", "", ["maya"], late)
    assert connected.create_meetup("alex", "music", "Set", "", ["maya"], _times(connected, "music")[:2])


def test_next_options_are_future_and_bounded(store):
    for listing in ("park", "music", "market"):
        options = _times(store, listing)
        assert 2 <= len(options) <= 3
        assert all(datetime.fromisoformat(o) > FIXED_NOW for o in options)


def _meetup(store, invitees=("maya",)):
    times = _times(store)[:3]
    meetup = store.create_meetup("alex", "park", "Walk", "", list(invitees), times)
    return meetup, times


def test_vote_requires_acceptance_and_decline_clears_ballot(connected):
    meetup, times = _meetup(connected)
    with pytest.raises(RuleError):
        connected.vote("maya", meetup, [times[0]])
    connected.respond("maya", meetup, "Accepted")
    connected.vote("maya", meetup, [times[0], times[1]])
    assert sorted(connected.meetup("maya", meetup)["ballot"]) == sorted(times[:2])
    with pytest.raises(RuleError):
        connected.vote("maya", meetup, [])
    connected.respond("maya", meetup, "Declined")
    assert connected.meetup("maya", meetup)["ballot"] == []
    with pytest.raises(RuleError):
        connected.respond("maya", meetup, "Maybe")


def test_organizer_cannot_vote(connected):
    meetup, times = _meetup(connected)
    with pytest.raises(RuleError):
        connected.vote("alex", meetup, [times[0]])


def test_rsvp_needs_confirmed_meetup(connected):
    meetup, times = _meetup(connected)
    connected.respond("maya", meetup, "Accepted")
    with pytest.raises(RuleError):
        connected.rsvp("maya", meetup, "Going")
    connected.confirm("alex", meetup, times[0])
    with pytest.raises(RuleError):
        connected.rsvp("maya", meetup, "Sure")
    connected.rsvp("maya", meetup, "Maybe")
    assert connected.meetup("alex", meetup)["invites"][0]["rsvp"] == "Maybe"


def test_confirm_rejects_unknown_option(connected):
    meetup, _ = _meetup(connected)
    with pytest.raises(RuleError):
        connected.confirm("alex", meetup, "2030-01-01T10:00:00+00:00")


def test_confirm_rejects_option_that_has_passed(tmp_path, connected):
    meetup, times = _meetup(connected)
    later = Store(connected.path, now=lambda: datetime.fromisoformat(times[-1]) + timedelta(minutes=1),
                  catalog_at=FIXED_NOW)
    with pytest.raises(RuleError):
        later.confirm("alex", meetup, times[0])


def test_blocking_organizer_hides_meetup(connected):
    meetup, _ = _meetup(connected)
    connected.block("maya", "alex")
    with pytest.raises(RuleError):
        connected.meetup("maya", meetup)
    assert meetup not in {m["id"] for m in connected.meetups("maya")}
    assert meetup in {m["id"] for m in connected.meetups("alex")}


def test_idempotent_create_with_action_id(connected):
    times = _times(connected)[:2]
    first = connected.create_meetup("alex", "park", "Walk", "Hi", ["maya"], times, action_id="a-1")
    assert connected.create_meetup("alex", "park", "Walk", "Hi", ["maya"], times, action_id="a-1") == first
    with pytest.raises(RuleError):
        connected.create_meetup("alex", "park", "Walk", "Changed", ["maya"], times, action_id="a-1")


def test_booking_rules(connected):
    times = _times(connected, "music")[:2]
    meetup = connected.create_meetup("alex", "music", "Set", "", ["maya"], times)
    connected.confirm("alex", meetup, times[0])
    for party in (0, 9):
        with pytest.raises(RuleError):
            connected.book("alex", meetup, party)
    code = connected.book("alex", meetup, 4)
    assert connected.book("alex", meetup, 4) == code
    with pytest.raises(RuleError):
        connected.book("alex", meetup, 5)


def test_catalog_is_relative_to_the_clock():
    catalog = listing_catalog(FIXED_NOW)
    saturday = upcoming_saturday(FIXED_NOW)
    assert catalog["market"]["starts"].astimezone(NY).date() == saturday
    assert catalog["park"]["starts"] is None


def test_upcoming_saturday_on_a_saturday_is_next_saturday():
    """Documented in fixtures.upcoming_saturday: on a Saturday the planning target is the coming weekend."""
    saturday_morning = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)  # Sat 09:00 New York
    today = saturday_morning.astimezone(NY).date()
    assert upcoming_saturday(saturday_morning) == today + timedelta(days=7)
    friday = datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)
    assert upcoming_saturday(friday) == today


def test_past_event_is_past_on_saturday_morning(tmp_path):
    saturday_morning = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)
    store = Store(tmp_path / "sat.db", now=lambda: saturday_morning)
    assert "past" not in {row["id"] for row in store.search()}

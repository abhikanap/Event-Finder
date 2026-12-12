"""Store.reset() and Store.profiles(), the helpers the sidebar uses instead of raw SQL."""
from event_finder.fixtures import PEOPLE, PEOPLE_SETTINGS
from scenarios.catalog import next_options


def _count(store, table):
    with store.tx() as db:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_reset_clears_activity_and_reseeds(connected):
    store = connected
    meetup = store.create_meetup("alex", "park", "Walk", "", ["maya"], next_options(store, store.listings["park"])[:2])
    store.favorite("alex", "park")
    store.favorite("alex", "past", save=False)
    store.block("jordan", "sam")
    alex = store.profile("alex")
    store.save_profile("alex", "Renamed", alex["boroughs"], alex["interests"], alex["availability"], 5, 0, 0)
    assert store.meetups("alex")[0]["id"] == meetup

    store.reset()

    for table in ("meetup", "option", "invitation", "ballot", "booking", "connection", "block"):
        assert _count(store, table) == 0, table
    assert store.meetups("alex") == []
    assert store.favorites("alex") == {"past"}
    assert _count(store, "favorite") == 1
    assert _count(store, "profile") == len(PEOPLE)
    alex = store.profile("alex")
    assert (alex["name"], alex["discoverable"], alex["schedule_share"]) == (PEOPLE["alex"][0], 1, 1)
    assert store.people("alex")[0]["state"] == "Connect"


def test_reset_is_repeatable(store):
    store.reset()
    fresh_profiles = store.profiles()
    store.reset()
    assert store.profiles() == fresh_profiles


def test_profiles_ordered_by_name_with_settings(store):
    rows = store.profiles()
    assert [row["id"] for row in rows] and len(rows) == len(PEOPLE)
    assert [row["name"] for row in rows] == sorted(row["name"] for row in rows)
    by_id = {row["id"]: row for row in rows}
    assert by_id["omar"]["discoverable"] == 0
    assert by_id["tom"]["schedule_share"] == 0
    assert by_id["priya"]["budget"] == PEOPLE_SETTINGS["priya"]["budget"]
    assert isinstance(by_id["alex"]["interests"], list)
    assert set(rows[0]) >= {"id", "name", "bio", "boroughs", "interests", "availability",
                            "budget", "discoverable", "schedule_share"}

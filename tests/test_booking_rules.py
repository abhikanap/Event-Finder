"""Booking rules are data-driven (data/listings.json ``booking``): Store, UI and agent tool share one source."""
from datetime import timedelta

import pytest

from event_finder import tracking
from event_finder.agent import tools
from event_finder.agent.tools import ToolContext, run_tool
from event_finder.fixtures import LISTINGS
from event_finder.store import RuleError

TERMS_TEXT = "Simulated provider: free cancellation up to 24 hours before the start; no live charge is made."


def confirmed_meetup(store, listing="music"):
    store.connect("alex", "maya")
    store.connect("maya", "alex")
    anchor = store.listings[listing]["starts"] or store.clock() + timedelta(days=3)
    starts = [(anchor - timedelta(minutes=m)).isoformat() for m in (90, 0)]
    meetup = store.create_meetup("alex", listing, "Plan", "Hi", ["maya"], starts)
    store.respond("maya", meetup, "Accepted")
    store.confirm("alex", meetup, starts[-1])
    return meetup


def test_only_music_carries_booking_data():
    assert [item["id"] for item in LISTINGS if item.get("booking")] == ["music"]


def test_booking_terms_for_bookable_listing(store):
    terms = store.booking_terms("music")
    assert terms == {"provider": "Demo reservations (simulated)", "price_per_person": 15, "max_party": 8,
                     "cancellation": TERMS_TEXT}
    assert terms["price_per_person"] == store.listings["music"]["price"]
    assert store.is_bookable("music") is True
    terms["max_party"] = 99  # a copy: callers cannot mutate the catalog
    assert store.booking_terms("music")["max_party"] == 8


@pytest.mark.parametrize("listing_id", ["park", "market", "no-such-listing"])
def test_non_bookable_listings(store, listing_id):
    assert store.booking_terms(listing_id) is None
    assert store.is_bookable(listing_id) is False
    assert store.booking_total(listing_id, 2) is None


@pytest.mark.parametrize("party", [1, 2, 8])
def test_total_is_party_times_price_per_person(store, party):
    assert store.booking_total("music", party) == party * store.booking_terms("music")["price_per_person"]


def test_store_book_uses_helpers_with_same_messages(store):
    park = confirmed_meetup(store, "park")
    with pytest.raises(RuleError, match="^This listing has no simulated reservation provider.$"):
        store.book("alex", park, 2)
    music = confirmed_meetup(store, "music")
    with pytest.raises(RuleError, match="^Only the organizer can book for 1 to 8 people after confirmation.$"):
        store.book("alex", music, 9)
    assert store.book("alex", music, 2).startswith("DEMO-")


def test_tool_shows_store_terms_and_total(store):
    meetup = confirmed_meetup(store)
    ctx = ToolContext(store=store, actor="alex", activity=tracking.Activity("pytest-booking-rules"))
    summary = run_tool(ctx, "book_listing", {"meetup_id": meetup, "party": 3})["result"]["pending_action"]["summary"]
    assert summary["cancellation_terms"] == store.booking_terms("music")["cancellation"]
    assert summary["total_price"] == tools.price_label(store.booking_total("music", 3)) == "$45"
    assert tools.CANCEL_TERMS == store.booking_terms("music")["cancellation"]
    assert tools.BOOKABLE_LISTINGS == {lid for lid in store.listings if store.is_bookable(lid)}

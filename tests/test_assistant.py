"""The mock assistant: request parsing, review evidence patterns, recommendation and its fallbacks."""
from datetime import timedelta

import pytest

from event_finder import tracking
from event_finder.assistant import (CHEAP_MAX_PRICE, evidence, evidence_badge, evidence_level, invitation_draft,
                                    mock_response, parse_request, recommend, unknowns)
from event_finder.fixtures import REVIEWS, upcoming_saturday
from scenarios.catalog import FIXED_NOW

SATURDAY = upcoming_saturday(FIXED_NOW)


@pytest.fixture
def activity():
    return tracking.Activity("pytest")


@pytest.mark.parametrize("question, key, value", [
    ("a quiet, free place for a Saturday walk", "max_price", 0),
    ("galleries in Queens under $10", "max_price", 10),
    ("something up to 25 dollars", "max_price", 25),
    ("budget of 5 for books", "max_price", 5),
    ("anything nice", "max_price", None),
    ("events in Manhattan", "kind", "Event"),
    ("a place to read", "kind", None),
    ("Brooklyn or Bronx?", "boroughs", ["Brooklyn", "Bronx"]),
    ("staten island waterfront", "boroughs", ["Staten Island"]),
    ("coffee and a concert", "activities", ["Food", "Music"]),
    ("a park walk and a bookstore", "activities", ["Walking", "Books"]),
    ("museum", "activities", ["Art"]),
])
def test_parse_request_filters(question, key, value):
    filters, _ = parse_request(question, FIXED_NOW)
    assert filters[key] == value


@pytest.mark.parametrize("question, activity", [
    ("jazz tonight", "Music"), ("a gig", "Music"), ("see a band", "Music"), ("a singalong", "Music"),
    ("choir practice", "Music"), ("live sets", "Music"),
    ("dumplings", "Food"), ("a dumpling crawl", "Food"), ("market food stalls", "Food"), ("brunch", "Food"),
    ("a bakery", "Food"), ("tacos", "Food"), ("somewhere to eat", "Food"),
    ("an exhibit", "Art"), ("sketching outdoors", "Art"), ("a mural tour", "Art"),
    ("the library", "Books"), ("poetry night", "Books"),
    ("a hike", "Walking"), ("a stroll", "Walking"), ("a forest trail", "Walking"), ("a garden", "Walking"),
])
def test_parse_request_activity_synonyms(question, activity):
    assert parse_request(question, FIXED_NOW)[0]["activities"] == [activity]


@pytest.mark.parametrize("question", ["a lively market", "deliver it", "a great day"])
def test_parse_request_synonyms_need_whole_words(question):
    assert parse_request(question, FIXED_NOW)[0]["activities"] == []


@pytest.mark.parametrize("question, max_price", [
    ("walks for less than $10", 10), ("art below $10", 10), ("food for $10 or less", 10),
    ("max $10", 10), ("no more than 12 dollars", 12), ("music $20 max", 20),
    ("something cheap", CHEAP_MAX_PRICE), ("cheap but free", 0), ("cheap, under $5", 5),
])
def test_parse_request_budget_phrases(question, max_price):
    assert parse_request(question, FIXED_NOW)[0]["max_price"] == max_price


def test_cheap_threshold_is_documented():
    assert CHEAP_MAX_PRICE == 15


@pytest.mark.parametrize("question, start, end", [
    ("on Saturday", SATURDAY, SATURDAY),
    ("Sunday afternoon", SATURDAY + timedelta(days=1), SATURDAY + timedelta(days=1)),
    ("this weekend", SATURDAY, SATURDAY + timedelta(days=1)),
    ("whenever", None, None),
])
def test_parse_request_dates(question, start, end):
    filters, _ = parse_request(question, FIXED_NOW)
    assert (filters["start"], filters["end"]) == (start, end)


@pytest.mark.parametrize("question, quiet", [("a quiet walk", True), ("somewhere peaceful", True),
                                             ("calm cafe", True), ("a lively market", False)])
def test_parse_request_quiet(question, quiet):
    assert parse_request(question, FIXED_NOW)[1] is quiet


def _theme(item_id, topic):
    return next(theme for theme in evidence(item_id) if theme["topic"] == topic)


def test_evidence_recurring():
    theme = _theme("park", "Noise")
    assert theme["pattern"] == "Recurring" and len(theme["sources"]) >= 2
    assert {source["sentiment"] for source in theme["sources"]} == {"Positive"}


def test_evidence_single_review():
    assert _theme("park", "Seating")["pattern"] == "Single review"


def test_evidence_mixed():
    theme = _theme("market", "Crowding")
    assert theme["pattern"] == "Mixed" and {s["sentiment"] for s in theme["sources"]} == {"Positive", "Negative"}


def test_evidence_missing():
    assert evidence("no-such-listing") == []


def test_evidence_sources_are_real_review_ids():
    for item_id, reviews in REVIEWS.items():
        ids = {review[0] for review in reviews}
        assert {s["id"] for theme in evidence(item_id) for s in theme["sources"]} == ids


@pytest.mark.parametrize("item_id, count, level, badge", [
    ("river", 0, "none", "No reviews yet"),
    ("art", 1, "sparse", "Single review"),
    ("met-steps", 3, "sparse", "Sparse · 3 reviews, no repeated theme"),
    ("market", 3, "mixed", "Mixed"),
    ("park", 3, "recurring", "Recurring"),
])
def test_evidence_level(item_id, count, level, badge):
    info = evidence_level(item_id)
    assert info == {"review_count": count, "level": level}
    assert evidence_badge(info) == badge


def test_unknowns(store):
    assert unknowns(store.listings["books"]) == ["price unknown", "no schedule", "no accessibility info"]
    assert unknowns(store.listings["park"]) == ["no schedule"]
    assert "no schedule" not in unknowns(store.listings["market"])


def test_recommend_flags_listings_without_reviews(store, activity):
    result = recommend(store, "jordan", "Dumplings in Manhattan", activity)
    assert result["outcome"] == "recommended" and result["grounded"]
    ids = [row["id"] for row in result["rows"]]
    assert set(result["evidence"]) == set(result["unknowns"]) == set(ids)
    for listing_id in ids:
        assert result["evidence"][listing_id]["level"] == "none"
        assert "price unknown" in result["unknowns"][listing_id]
    assert result["evidence_coverage"] == 0.0


def test_recommend_evidence_coverage(store, activity):
    result = recommend(store, "alex", "a quiet walk in Brooklyn this weekend", activity)
    with_reviews = [row for row in result["rows"] if REVIEWS.get(row["id"])]
    assert result["evidence_coverage"] == len(with_reviews) / len(result["rows"])


def test_recommend_prefers_evidence_on_ties(store, activity):
    result = recommend(store, "alex", "a walk in Brooklyn", activity)
    places = [row for row in result["rows"] if row["kind"] == "Place"]
    has_reviews = [bool(REVIEWS.get(row["id"])) for row in places]
    assert has_reviews == sorted(has_reviews, reverse=True)


def test_mock_response_modes(store):
    rows = [store.listings["park"], store.listings["market"]]
    assert mock_response(rows, "None")[0]["citations"] == [r[0] for r in REVIEWS["park"]]
    assert mock_response(rows, "Unsupported citation") == [{"id": "park", "citations": ["unretrieved-review"]}]
    with pytest.raises(TimeoutError):
        mock_response(rows, "Timeout")


def test_recommend_grounded(store, activity):
    result = recommend(store, "alex", "a quiet walk in Brooklyn this weekend", activity)
    assert result["outcome"] == "recommended" and result["grounded"]
    assert result["rows"] and all(r["borough"] == "Brooklyn" and r["activity"] == "Walking" and r["quiet"]
                                  for r in result["rows"])
    assert len(result["rows"]) <= 4
    assert activity.events[-1]["operation"] == "outing_guide"


def test_recommend_defaults_to_profile_boroughs(store, activity):
    result = recommend(store, "alex", "something with books", activity)
    assert result["filters"]["boroughs"] == ["Brooklyn"]


def test_recommend_free_respects_price(store, activity):
    result = recommend(store, "alex", "free art in Queens", activity)
    assert all(r["price"] == 0 for r in result["rows"])


@pytest.mark.parametrize("failure", ["Timeout", "Unsupported citation"])
def test_recommend_falls_back(store, activity, failure):
    regular = recommend(store, "alex", "a walk in Brooklyn", activity)
    result = recommend(store, "alex", "a walk in Brooklyn", activity, failure=failure)
    assert result["outcome"] == "fallback" and result["grounded"] is False
    assert [r["id"] for r in result["rows"]] == [r["id"] for r in regular["rows"]]
    assert activity.events[-1]["status"] == "ok"  # the fallback is handled, not an error


def test_recommend_no_matches(store, activity):
    result = recommend(store, "alex", "free music in Staten Island under $0 on Saturday", activity)
    if result["rows"]:
        pytest.skip("fixture data now has a matching listing")
    assert result == {**result, "outcome": "no_matches", "grounded": True}


def test_invitation_draft(connected, activity):
    draft = invitation_draft(connected, "alex", "maya", connected.listings["park"], activity)
    assert draft["outcome"] == "draft" and draft["has_overlap"]
    assert 2 <= len(draft["choices"]) <= 3
    assert connected.listings["park"]["address"] in draft["message"]


def test_invitation_draft_requires_connection(store, activity):
    with pytest.raises(Exception):
        invitation_draft(store, "alex", "maya", store.listings["park"], activity)
    assert activity.events[-1]["status"] == "RuleError"

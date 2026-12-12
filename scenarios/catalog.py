"""The scenario catalogue: every behaviour the Event Finder demo must show, as SCRIPTED steps with code checks.

Each scenario has
  * the demo ACTORS it uses (stable people IDs: alex, maya, jordan, sam),
  * STEPS: a function that drives the real Store and assistant against a fresh temp database and a fixed clock,
    and returns the facts it observed (a dict),
  * CRITERIA: what the scenario proves, in plain language (shown in reports and docs),
  * EXPECT: the facts the steps must observe - code, not opinion (fact name -> expected value),
  * the implementation PHASE it proves (1 seeded discovery, 2 social workflow, 3 assistant; see Ideation.md).

The mock model is deterministic, so there is no user simulator and no LLM judge. A LangWatch Scenario layer
(simulated users + judge, as in the Kartify repo) is an optional future step once a real model is plugged in.

Only stable fixture IDs are used (listings park, market, books, art, river, garden, water, music; people alex, maya,
jordan, sam) and no scenario asserts a total count of listings or people, so the fixture data can grow freely.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from event_finder.assistant import evidence, mock_response, next_options, recommend
from event_finder.fixtures import REVIEWS
from event_finder.store import RuleError, Store

# Wednesday 9 December 2026, 10:00 in New York. The demo Saturday is then 12 December.
FIXED_NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)


@dataclass
class Context:
    """What a scenario's steps get: a Store on a fresh database, the suite Activity, and small helpers."""

    store: Store
    activity: object
    notes: list = field(default_factory=list)

    def rejected(self, function, *args, **kwargs) -> bool:
        """True when the call is refused with a RuleError (an application rule), False when it succeeds."""
        try:
            function(*args, **kwargs)
        except RuleError as exc:
            self.notes.append(f"rejected: {exc}")
            return True
        return False

    def connect(self, a: str, b: str) -> str:
        self.store.connect(a, b)
        return self.store.connect(b, a)

    def times(self, listing: str = "park") -> list[str]:
        return next_options(self.store, self.store.listings[listing])


def make_store(path, now: datetime = FIXED_NOW, catalog_at: datetime | None = None) -> Store:
    return Store(path, now=lambda: now, catalog_at=catalog_at)


@dataclass
class ScenarioSpec:
    id: str
    title: str
    category: str
    actors: list[str]
    steps: Callable[[Context], dict]
    criteria: list[str]
    expect: dict
    phase: int = 1
    now: datetime = FIXED_NOW                 # the Store clock
    catalog_at: datetime | None = None         # when event times are laid out (defaults to `now`)

    @property
    def stage(self) -> int:
        return self.phase


# ── Phase 1 · seeded discovery ────────────────────────────────────────────────────────────────────────────────
def brooklyn_park(ctx: Context) -> dict:
    rows = ctx.store.search(boroughs=["Brooklyn"])
    park = next((row for row in rows if row["id"] == "park"), None)
    return {"park_listed": park is not None,
            "has_coordinates": bool(park and park["lat"] is not None and park["lon"] is not None),
            "all_brooklyn": all(row["borough"] == "Brooklyn" for row in rows),
            "is_place": bool(park and park["kind"] == "Place")}


def favorite_persists(ctx: Context) -> dict:
    ctx.store.favorite("alex", "park")
    reopened = Store(ctx.store.path, now=ctx.store.clock)
    before = "park" in reopened.favorites("alex")
    reopened.favorite("alex", "park", save=False)
    after = "park" in Store(ctx.store.path, now=ctx.store.clock).favorites("alex")
    return {"saved_after_reload": before, "removed_after_unsave": not after,
            "unknown_listing_rejected": ctx.rejected(ctx.store.favorite, "alex", "no-such-listing")}


def cost_filter(ctx: Context) -> dict:
    free = ctx.store.search(max_price=0)
    cheap = ctx.store.search(max_price=10)
    unfiltered = ctx.store.search()
    return {"unknown_price_shown_without_filter": any(row["id"] == "books" for row in unfiltered),
            "unknown_price_omitted_free": all(row["price"] is not None for row in free),
            "unknown_price_omitted_cheap": all(row["price"] is not None for row in cheap),
            "books_omitted": not any(row["id"] == "books" for row in cheap),
            "free_within_budget": all(row["price"] == 0 for row in free) and bool(free),
            "cheap_within_budget": all(row["price"] <= 10 for row in cheap)}


def past_event(ctx: Context) -> dict:
    # catalog_at is the Wednesday, the clock is the Monday after: the weekend's market is over.
    ctx.connect("alex", "maya")
    later = ctx.store.clock() + timedelta(days=1)
    starts = [(later + timedelta(hours=h)).isoformat() for h in (0, 1)]
    return {"market_hidden_from_search": not any(r["id"] == "market" for r in ctx.store.search()),
            "meetup_rejected": ctx.rejected(ctx.store.create_meetup, "alex", "market", "Market", "", ["maya"], starts),
            "place_still_allowed": bool(ctx.store.create_meetup("alex", "park", "Walk", "", ["maya"], starts))}


# ── Phase 2 · social workflow ─────────────────────────────────────────────────────────────────────────────────
def people_ranking(ctx: Context) -> dict:
    s = ctx.store
    s.block("alex", "jordan")
    sam = s.profile("sam")
    s.save_profile("sam", sam["name"], sam["boroughs"], sam["interests"], sam["availability"], sam["budget"], 0,
                   sam["schedule_share"])
    alex_view = {row["id"]: row for row in s.people("alex")}
    maya_view = {row["id"] for row in s.people("maya")}
    jordan_view = {row["id"] for row in s.people("jordan")}
    maya = alex_view.get("maya")
    return {"blocked_hidden": "jordan" not in alex_view, "block_is_mutual": "alex" not in jordan_view,
            "non_discoverable_hidden": "sam" not in alex_view and "sam" not in maya_view,
            "maya_suggested": maya is not None,
            "maya_has_reason": bool(maya and (maya["shared"] or maya["boroughs"])),
            "blocked_connect_rejected": ctx.rejected(s.connect, "alex", "jordan"),
            "hidden_connect_rejected": ctx.rejected(s.connect, "maya", "sam")}


def connection_opt_in(ctx: Context) -> dict:
    s = ctx.store
    first = s.connect("alex", "maya")
    maya_sees = next(row["state"] for row in s.people("maya") if row["id"] == "alex")
    invite_blocked = ctx.rejected(s.create_meetup, "alex", "park", "Walk", "", ["maya"], ctx.times())
    windows_blocked = ctx.rejected(s.suggested_windows, "alex", "maya")
    repeat = s.connect("alex", "maya")
    second = s.connect("maya", "alex")
    return {"first_request": first, "maya_sees": maya_sees, "repeat_request": repeat,
            "meetup_before_accept_rejected": invite_blocked, "windows_before_accept_rejected": windows_blocked,
            "after_both": second, "shared_windows": s.suggested_windows("alex", "maya")}


def full_flow(ctx: Context) -> dict:
    s = ctx.store
    s.favorite("alex", "park")
    ctx.connect("alex", "maya")
    times = ctx.times()[:3]
    meetup = s.create_meetup("alex", "park", "Saturday walk", "Join me?", ["maya"], times)
    in_list = any(m["id"] == meetup for m in s.meetups("maya"))
    s.respond("maya", meetup, "Accepted")
    s.vote("maya", meetup, [times[1]])
    s.confirm("alex", meetup, times[1])
    s.rsvp("maya", meetup, "Going")
    view = s.meetup("maya", meetup)
    return {"options_offered": len(times), "listed_for_invitee": in_list, "state": view["state"],
            "selected_is_voted": view["selected"] == times[1], "rsvp": view["invitation"]["rsvp"],
            "one_option_rejected": ctx.rejected(s.create_meetup, "alex", "park", "Walk", "", ["maya"], times[:1])}


def _polling(ctx: Context, invitees=("maya",)):
    for person in invitees:
        ctx.connect("alex", person)
    times = ctx.times()[:3]
    meetup = ctx.store.create_meetup("alex", "park", "Saturday walk", "", list(invitees), times)
    for person in invitees:
        ctx.store.respond(person, meetup, "Accepted")
    return meetup, times


def change_vote(ctx: Context) -> dict:
    meetup, times = _polling(ctx)
    ctx.store.vote("maya", meetup, [times[0]])
    ctx.store.vote("maya", meetup, [times[2]])
    view = ctx.store.meetup("maya", meetup)
    votes = {o["starts"]: o["votes"] for o in view["options"]}
    return {"ballot_replaced": view["ballot"] == [times[2]], "old_option_votes": votes[times[0]],
            "new_option_votes": votes[times[2]],
            "unproposed_time_rejected": ctx.rejected(ctx.store.vote, "maya", meetup, ["2030-01-01T10:00:00+00:00"])}


def tie_then_confirm(ctx: Context) -> dict:
    meetup, times = _polling(ctx, ("maya", "jordan"))
    ctx.store.vote("maya", meetup, [times[0]])
    ctx.store.vote("jordan", meetup, [times[1]])
    votes = [o["votes"] for o in ctx.store.meetup("alex", meetup)["options"]]
    invitee_confirm = ctx.rejected(ctx.store.confirm, "maya", meetup, times[0])
    ctx.store.confirm("alex", meetup, times[1])
    view = ctx.store.meetup("jordan", meetup)
    return {"tied": votes.count(1) == 2, "invitee_cannot_confirm": invitee_confirm, "state": view["state"],
            "organizer_choice_kept": view["selected"] == times[1]}


def vote_after_confirm(ctx: Context) -> dict:
    meetup, times = _polling(ctx)
    ctx.store.vote("maya", meetup, [times[0]])
    ctx.store.confirm("alex", meetup, times[0])
    return {"vote_rejected": ctx.rejected(ctx.store.vote, "maya", meetup, [times[1]]),
            "second_confirm_rejected": ctx.rejected(ctx.store.confirm, "alex", meetup, times[1]),
            "selected_unchanged": ctx.store.meetup("maya", meetup)["selected"] == times[0]}


def cancellation(ctx: Context) -> dict:
    meetup, times = _polling(ctx)
    invitee_cancel = ctx.rejected(ctx.store.cancel, "maya", meetup)
    ctx.store.cancel("alex", meetup)
    view = ctx.store.meetup("maya", meetup)
    return {"invitee_cannot_cancel": invitee_cancel, "invitee_sees": view["state"],
            "still_listed": any(m["id"] == meetup for m in ctx.store.meetups("maya")),
            "respond_rejected": ctx.rejected(ctx.store.respond, "maya", meetup, "Declined"),
            "vote_rejected": ctx.rejected(ctx.store.vote, "maya", meetup, [times[0]])}


def private_page(ctx: Context) -> dict:
    meetup, times = _polling(ctx)
    return {"outsider_open_rejected": ctx.rejected(ctx.store.meetup, "sam", meetup),
            "outsider_not_listed": not any(m["id"] == meetup for m in ctx.store.meetups("sam")),
            "outsider_vote_rejected": ctx.rejected(ctx.store.vote, "sam", meetup, [times[0]]),
            "outsider_respond_rejected": ctx.rejected(ctx.store.respond, "sam", meetup, "Accepted"),
            "invitee_can_open": ctx.store.meetup("maya", meetup)["id"] == meetup}


def retried_send(ctx: Context) -> dict:
    s = ctx.store
    ctx.connect("alex", "maya")
    times = ctx.times()[:2]
    args = ("alex", "park", "Saturday walk", "Join me?", ["maya"], times)
    first = s.create_meetup(*args, action_id="send-123")
    second = s.create_meetup(*args, action_id="send-123")
    third = s.create_meetup("alex", "park", " Saturday walk ", "Join me? ", ["maya", "maya"], list(reversed(times)),
                            action_id="send-123")
    ids = [m["id"] for m in s.meetups("alex")]
    return {"same_id": first == second == third, "one_meetup": ids.count("send-123") == 1,
            "invitee_has_one": [m["id"] for m in s.meetups("maya")].count("send-123") == 1,
            "different_plan_rejected": ctx.rejected(s.create_meetup, "alex", "park", "Other", "", ["maya"], times,
                                                    action_id="send-123")}


def booking(ctx: Context) -> dict:
    s = ctx.store
    ctx.connect("alex", "maya")
    times = ctx.times("music")
    meetup = s.create_meetup("alex", "music", "Sunset set", "", ["maya"], times[:2])
    before_confirm = ctx.rejected(s.book, "alex", meetup, 2)
    s.respond("maya", meetup, "Accepted")
    s.confirm("alex", meetup, times[0])
    code = s.book("alex", meetup, 2)
    retry = s.book("alex", meetup, 2)
    park, park_times = _polling_park(ctx)
    s.confirm("alex", park, park_times[0])
    return {"before_confirm_rejected": before_confirm, "code_issued": code.startswith("DEMO-"),
            "retry_same_code": code == retry,
            "different_party_rejected": ctx.rejected(s.book, "alex", meetup, 3),
            "invitee_cannot_book": ctx.rejected(s.book, "maya", meetup, 2),
            "non_bookable_rejected": ctx.rejected(s.book, "alex", park, 2),
            "booking_visible": (s.meetup("maya", meetup)["booking"] or {}).get("id") == code}


def _polling_park(ctx: Context):
    times = ctx.times()[:2]
    meetup = ctx.store.create_meetup("alex", "park", "Walk", "", ["maya"], times)
    return meetup, times


# ── Phase 3 · assistant ───────────────────────────────────────────────────────────────────────────────────────
QUESTION = "Something quiet for a walk in Brooklyn this weekend"


def assistant_grounded(ctx: Context) -> dict:
    result = recommend(ctx.store, "alex", QUESTION, ctx.activity)
    rows = result["rows"]
    draft = mock_response(rows, "None") if rows else []
    known = {review[0] for reviews in REVIEWS.values() for review in reviews}
    cited = [c for item in draft for c in item["citations"]]
    return {"outcome": result["outcome"], "grounded": result["grounded"],
            "park_recommended": any(r["id"] == "park" for r in rows),
            "respects_filters": bool(rows) and all(r["borough"] == "Brooklyn" and r["activity"] == "Walking" and r["quiet"]
                                                   for r in rows),
            "citations_present": bool(cited), "citations_known": set(cited) <= known,
            "park_evidence_recurring": any(t["pattern"] == "Recurring" for t in evidence("park"))}


def assistant_timeout(ctx: Context) -> dict:
    result = recommend(ctx.store, "alex", QUESTION, ctx.activity, failure="Timeout")
    regular = recommend(ctx.store, "alex", QUESTION, ctx.activity)
    return {"outcome": result["outcome"], "grounded": result["grounded"], "regular_results_shown": bool(result["rows"]),
            "same_as_regular": [r["id"] for r in result["rows"]] == [r["id"] for r in regular["rows"]]}


def assistant_unsupported(ctx: Context) -> dict:
    result = recommend(ctx.store, "alex", QUESTION, ctx.activity, failure="Unsupported citation")
    return {"outcome": result["outcome"], "grounded": result["grounded"], "regular_results_shown": bool(result["rows"]),
            "filters_kept": result["filters"]["boroughs"] == ["Brooklyn"]}


SCENARIOS: list[ScenarioSpec] = [
    ScenarioSpec("brooklyn-park", "Find a Brooklyn park in the list and on the map", "Discovery", ["alex"], brooklyn_park,
                 ["Filtering by Brooklyn lists the Prospect Park listing", "The park has coordinates for its map pin",
                  "Every listed result is in Brooklyn"],
                 {"park_listed": True, "has_coordinates": True, "all_brooklyn": True, "is_place": True}, phase=1),
    ScenarioSpec("favorite-persists", "A saved favorite survives a reload", "Discovery", ["alex"], favorite_persists,
                 ["A favorite saved by Alex is still there when the store is reopened on the same database",
                  "Removing it also persists", "Unknown listings cannot be saved"],
                 {"saved_after_reload": True, "removed_after_unsave": True, "unknown_listing_rejected": True}, phase=1),
    ScenarioSpec("cost-filter", "A price limit omits listings with unknown prices", "Discovery", ["alex"], cost_filter,
                 ["Without a price limit, a listing with an unknown price is shown",
                  "With any price limit, listings with unknown prices are left out rather than assumed free",
                  "Every result respects the limit"],
                 {"unknown_price_shown_without_filter": True, "unknown_price_omitted_free": True,
                  "unknown_price_omitted_cheap": True, "books_omitted": True, "free_within_budget": True,
                  "cheap_within_budget": True}, phase=1),
    ScenarioSpec("past-event", "A past event cannot start a meetup", "Discovery", ["alex", "maya"], past_event,
                 ["An event whose start has passed is hidden from search",
                  "Proposing a meetup for it is refused", "Places without a start time still work"],
                 {"market_hidden_from_search": True, "meetup_rejected": True, "place_still_allowed": True}, phase=1,
                 now=FIXED_NOW + timedelta(days=5), catalog_at=FIXED_NOW),
    ScenarioSpec("people-ranking", "People suggestions respect blocks and discoverability", "Social",
                 ["alex", "maya", "jordan", "sam"], people_ranking,
                 ["A blocked person is hidden from both sides", "A non-discoverable profile is not suggested",
                  "Each suggestion carries a reason (shared interests or boroughs)",
                  "Blocked and hidden profiles cannot be sent requests"],
                 {"blocked_hidden": True, "block_is_mutual": True, "non_discoverable_hidden": True, "maya_suggested": True,
                  "maya_has_reason": True, "blocked_connect_rejected": True, "hidden_connect_rejected": True}, phase=2),
    ScenarioSpec("connection-opt-in", "A connection needs both people to opt in", "Social", ["alex", "maya"],
                 connection_opt_in,
                 ["A one-sided request stays 'Requested' and Maya sees 'Accept request'",
                  "No invitation or shared schedule before both opt in", "After Maya accepts, both are connected"],
                 {"first_request": "Requested", "maya_sees": "Accept request", "repeat_request": "Requested",
                  "meetup_before_accept_rejected": True, "windows_before_accept_rejected": True,
                  "after_both": "Connected", "shared_windows": ["Weekend mornings"]}, phase=2),
    ScenarioSpec("full-meetup-flow", "Alex plans a walk with Maya from proposal to RSVP", "Meetups", ["alex", "maya"],
                 full_flow,
                 ["Alex proposes three times for the park to Maya", "Maya accepts and votes",
                  "Alex confirms the voted time and Maya RSVPs Going", "A single proposed time is refused"],
                 {"options_offered": 3, "listed_for_invitee": True, "state": "confirmed", "selected_is_voted": True,
                  "rsvp": "Going", "one_option_rejected": True}, phase=2),
    ScenarioSpec("change-vote", "An invitee changes a vote while polling", "Meetups", ["alex", "maya"], change_vote,
                 ["A second vote replaces the first", "Vote counts move with it", "Times that were not proposed are refused"],
                 {"ballot_replaced": True, "old_option_votes": 0, "new_option_votes": 1, "unproposed_time_rejected": True},
                 phase=2),
    ScenarioSpec("tie-organizer-confirms", "A tied poll is settled by the organizer", "Meetups",
                 ["alex", "maya", "jordan"], tie_then_confirm,
                 ["Two invitees vote for different times and the poll is tied", "Only the organizer can confirm",
                  "The organizer's choice becomes the selected time"],
                 {"tied": True, "invitee_cannot_confirm": True, "state": "confirmed", "organizer_choice_kept": True},
                 phase=2),
    ScenarioSpec("vote-after-confirm", "Votes after confirmation are refused", "Meetups", ["alex", "maya"],
                 vote_after_confirm,
                 ["After confirmation, new votes are refused", "The poll cannot be confirmed twice",
                  "The selected time does not change"],
                 {"vote_rejected": True, "second_confirm_rejected": True, "selected_unchanged": True}, phase=2),
    ScenarioSpec("cancellation-visible", "A cancellation is visible to the invitee", "Meetups", ["alex", "maya"],
                 cancellation,
                 ["Only the organizer can cancel", "The invitee still sees the meetup, marked cancelled",
                  "The invitee can no longer respond or vote"],
                 {"invitee_cannot_cancel": True, "invitee_sees": "cancelled", "still_listed": True,
                  "respond_rejected": True, "vote_rejected": True}, phase=2),
    ScenarioSpec("private-page", "An unrelated account cannot open a private meetup", "Privacy",
                 ["alex", "maya", "sam"], private_page,
                 ["Sam, who was not invited, cannot open, list, vote on or respond to the meetup",
                  "Maya, who was invited, can open it"],
                 {"outsider_open_rejected": True, "outsider_not_listed": True, "outsider_vote_rejected": True,
                  "outsider_respond_rejected": True, "invitee_can_open": True}, phase=2),
    ScenarioSpec("retried-send", "A retried send creates one invitation", "Reliability", ["alex", "maya"], retried_send,
                 ["Sending twice with the same action ID returns the same meetup",
                  "Whitespace, duplicate invitees and option order do not create a second meetup",
                  "Reusing the action ID for a different plan is refused"],
                 {"same_id": True, "one_meetup": True, "invitee_has_one": True, "different_plan_rejected": True},
                 phase=3),
    ScenarioSpec("booking-idempotent", "A simulated booking is idempotent", "Reliability", ["alex", "maya"], booking,
                 ["Booking needs a confirmed meetup and the organizer", "Retrying the same party size returns the same code",
                  "A different party size is refused", "Listings without a reservation provider are refused"],
                 {"before_confirm_rejected": True, "code_issued": True, "retry_same_code": True,
                  "different_party_rejected": True, "invitee_cannot_book": True, "non_bookable_rejected": True,
                  "booking_visible": True}, phase=3),
    ScenarioSpec("assistant-grounded", "A recommendation is grounded in cited reviews", "Assistant", ["alex"],
                 assistant_grounded,
                 ["The request's borough, activity and 'quiet' are respected", "Prospect Park is recommended",
                  "Every recommendation cites only retrieved review IDs"],
                 {"outcome": "recommended", "grounded": True, "park_recommended": True, "respects_filters": True,
                  "citations_present": True, "citations_known": True, "park_evidence_recurring": True}, phase=3),
    ScenarioSpec("assistant-timeout", "A model timeout falls back to regular results", "Assistant", ["alex"],
                 assistant_timeout,
                 ["A simulated model timeout does not show an error page",
                  "The regular filtered results are shown instead, marked not grounded"],
                 {"outcome": "fallback", "grounded": False, "regular_results_shown": True, "same_as_regular": True},
                 phase=3),
    ScenarioSpec("assistant-unsupported-citation", "An unsupported citation falls back", "Assistant", ["alex"],
                 assistant_unsupported,
                 ["A draft citing a review that was not retrieved fails validation",
                  "The regular filtered results are shown instead"],
                 {"outcome": "fallback", "grounded": False, "regular_results_shown": True, "filters_kept": True}, phase=3),
]

BY_ID = {spec.id: spec for spec in SCENARIOS}
assert len(BY_ID) == len(SCENARIOS), "scenario IDs must be unique"

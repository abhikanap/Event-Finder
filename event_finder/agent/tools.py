"""Agent tools (docs/agent-design.md §2): plain functions over the Store, each wrapped in a tracking span.

Read tools return only what the signed-in actor may see in the UI, through Store methods that check access.
Action tools (propose_meetup, book_listing) NEVER write: they validate eagerly against the same Store rules and
return a ``pending_action`` (§5) that runs only through ``confirm_action``.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Callable
from uuid import uuid4

from ..assistant import evidence, evidence_level, next_options, unknowns
from ..fixtures import BOROUGHS, INTERESTS, LISTINGS, NY
from ..store import RuleError, Store

# Derived from the ``booking`` objects in data/listings.json, the same data Store.booking_terms reads.
# Kept as module constants for backward compatibility; book_listing asks the Store directly.
BOOKABLE_LISTINGS = frozenset(item["id"] for item in LISTINGS if item.get("booking"))
CANCEL_TERMS = next((item["booking"]["cancellation"] for item in LISTINGS if item.get("booking")), None)
MAX_RESULTS = 8


@dataclass
class ToolContext:
    store: Store
    actor: str
    activity: object                      # event_finder.tracking.Activity
    now: datetime | None = None           # defaults to store.clock()

    def __post_init__(self):
        if self.now is None:
            self.now = self.store.clock()


@dataclass
class ToolSpec:
    name: str
    fn: Callable
    kind: str                             # "read" | "action"
    description: str
    args: dict = field(default_factory=dict)


# ── formatting helpers ────────────────────────────────────────────────────────────────────────────────────────
def fmt_time(value) -> str:
    """New York time like the UI: 'Sat Dec 12, 10:00 AM ET'."""
    if not value:
        return "No fixed schedule"
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.astimezone(NY).strftime("%a %b %-d, %-I:%M %p ET")


def price_label(price) -> str:
    return "Price unknown" if price is None else "Free" if price == 0 else f"${price:g}"


def _iso(value):
    return value.isoformat() if value else None


def _listing_row(item) -> dict:
    return {"id": item["id"], "title": item["title"], "kind": item["kind"], "borough": item["borough"],
            "activity": item["activity"], "price": item["price"], "starts": _iso(item["starts"]),
            "when": fmt_time(item["starts"]), "rating": item.get("rating"), "source": item.get("source"),
            "source_url": item.get("source_url"), "quiet": bool(item.get("quiet"))}


def _upcoming(ctx: ToolContext, item) -> bool:
    return not item["starts"] or item["starts"] > ctx.store.clock()


def _parse_day(value):
    if value in (None, ""):
        return None
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _as_list(value):
    if value in (None, ""):
        return []
    return [value] if isinstance(value, str) else list(value)


def _visible_people(ctx: ToolContext) -> list[dict]:
    """People the actor may see (Store.people applies block and discoverability rules)."""
    return ctx.store.people(ctx.actor)


def resolve_person(ctx: ToolContext, ref: str) -> dict | None:
    """Match an id, full name or first name against people visible to the actor. None when not found/ambiguous."""
    ref = (ref or "").strip().lower()
    if not ref:
        return None
    people = _visible_people(ctx)
    for person in people:
        if person["id"] == ref or person["name"].lower() == ref:
            return person
    firsts = [p for p in people if p["name"].split()[0].lower() == ref]
    return firsts[0] if len(firsts) == 1 else None


def list_connections(ctx: ToolContext) -> list[dict]:
    """The actor's connections, from Store.people states (the Store has no dedicated connection list).

    status: "accepted" | "requested" (actor asked) | "incoming" (the other person asked).
    """
    status = {"Connected": "accepted", "Requested": "requested", "Accept request": "incoming"}
    return [{"id": p["id"], "name": p["name"], "status": status[p["state"]]}
            for p in _visible_people(ctx) if p["state"] in status]


def _accepted_ids(ctx: ToolContext) -> set[str]:
    return {c["id"] for c in list_connections(ctx) if c["status"] == "accepted"}


# ── read tools ────────────────────────────────────────────────────────────────────────────────────────────────
def search_listings(ctx: ToolContext, boroughs=None, activities=None, max_price=None, kind=None,
                    start=None, end=None, quiet=False, limit=4) -> dict:
    profile = ctx.store.profile(ctx.actor)
    boroughs = [b for b in _as_list(boroughs) if b in BOROUGHS] or list(profile["boroughs"])
    activities = [a for a in _as_list(activities) if a in INTERESTS]
    filters = {"boroughs": boroughs, "activities": activities, "max_price": max_price,
               "kind": kind if kind in ("Event", "Place") else None,
               "start": _parse_day(start), "end": _parse_day(end)}
    rows = ctx.store.search(**filters, interests=profile["interests"])
    if quiet:
        rows = [row for row in rows if row["quiet"]]
    limit = max(1, min(int(limit or 4), MAX_RESULTS))
    shown = {**filters, "start": _iso(filters["start"]), "end": _iso(filters["end"]), "quiet": bool(quiet)}
    return {"listings": [_listing_row(row) for row in rows[:limit]], "filters": shown, "total": len(rows)}


def get_listing(ctx: ToolContext, listing_id) -> dict:
    item = ctx.store.listings.get(listing_id)
    if not item:
        return {"error": f"Unknown listing {listing_id!r}."}
    row = _listing_row(item)
    row.update({"address": item.get("address"), "detail": item.get("detail"), "access": item.get("access"),
                "last_checked": item.get("last_checked"), "upcoming": _upcoming(ctx, item),
                "bookable": item["id"] in BOOKABLE_LISTINGS, "unknowns": unknowns(item)})
    return {"listing": row}


def review_evidence(ctx: ToolContext, listing_id) -> dict:
    if listing_id not in ctx.store.listings:
        return {"error": f"Unknown listing {listing_id!r}."}
    info = evidence_level(listing_id)
    # Review quotes are untrusted source material: the responder must wrap them with guards.treat_as_data.
    return {"listing_id": listing_id, "level": info["level"], "review_count": info["review_count"],
            "themes": evidence(listing_id)}


def suggest_people(ctx: ToolContext, interest=None, limit=5) -> dict:
    """Shared information only: shared interests and boroughs, and the actor's own connection state."""
    people = []
    for person in _visible_people(ctx):
        if interest and interest not in person["shared"]:
            continue
        parts = []
        if person["shared"]:
            parts.append("shared interests: " + ", ".join(person["shared"]))
        if person["boroughs"]:
            parts.append("both in " + ", ".join(person["boroughs"]))
        people.append({"id": person["id"], "name": person["name"],
                       "reason": "; ".join(parts) or "no shared interests yet", "status": person["state"]})
    limit = max(1, min(int(limit or 5), MAX_RESULTS))
    return {"people": people[:limit]}


def my_connections(ctx: ToolContext) -> dict:
    return {"connections": list_connections(ctx)}


def shared_times(ctx: ToolContext, person, listing_id=None) -> dict:
    """Proposed times from shared availability. Needs an accepted connection and schedule sharing on both sides."""
    other = resolve_person(ctx, person)
    if not other or other["id"] not in _accepted_ids(ctx):
        return {"options": [], "windows_shared": 0, "reason": "You need an accepted connection with this person."}
    listing = {"starts": None}
    if listing_id:
        listing = ctx.store.listings.get(listing_id)
        if not listing:
            return {"options": [], "windows_shared": 0, "error": f"Unknown listing {listing_id!r}."}
        if not _upcoming(ctx, listing):
            return {"options": [], "windows_shared": 0, "error": "That listing has already happened."}
    windows = ctx.store.suggested_windows(ctx.actor, other["id"])  # re-checks the connection
    if not windows:
        return {"options": [], "windows_shared": 0, "person": other["id"],
                "reason": "No shared availability: one of you does not share a schedule, or your windows do not overlap."}
    options = next_options(ctx.store, listing, windows)
    return {"options": options, "options_ny": [fmt_time(o) for o in options], "windows_shared": len(windows),
            "person": other["id"]}


def my_meetups(ctx: ToolContext, meetup_id=None) -> dict:
    """Meetups the actor organises or is invited to; with meetup_id, its detail (access checked by the Store)."""
    if meetup_id:
        m = ctx.store.meetup(ctx.actor, meetup_id)  # RuleError when not visible to the actor
        return {"meetup": {"id": m["id"], "title": m["title"], "state": m["state"], "listing": m["listing"],
                           "selected": m["selected"], "selected_ny": fmt_time(m["selected"]) if m["selected"] else None,
                           "role": "organizer" if m["organizer"] == ctx.actor else "invitee",
                           "options": [{"starts": o["starts"], "when": fmt_time(o["starts"]), "votes": o["votes"]}
                                       for o in m["options"]],
                           "invites": m["invites"], "booking": m["booking"]}}
    rows = ctx.store.meetups(ctx.actor)
    return {"meetups": [{"id": r["id"], "title": r["title"], "state": r["state"], "selected": r["selected"],
                         "role": "organizer" if r["organizer"] == ctx.actor else "invitee", "listing": r["listing"]}
                        for r in rows]}


# ── action tools (never write) ────────────────────────────────────────────────────────────────────────────────
def _pending(kind, summary, args) -> dict:
    action_id = uuid4().hex
    if kind == "create_meetup":
        args = {**args, "action_id": action_id}
    return {"pending_action": {"id": action_id, "kind": kind, "summary": summary, "args": args}}


def _validate_times(ctx: ToolContext, listing, times) -> list[str] | str:
    starts = sorted(set(times))
    if len(starts) not in (2, 3):
        return "Propose two or three different times."
    now = ctx.store.clock()
    for start in starts:
        try:
            value = datetime.fromisoformat(start)
        except (TypeError, ValueError):
            return f"Not a valid time: {start!r}."
        if value.tzinfo is None:
            return f"Time {start!r} needs a time zone."
        if value <= now:
            return "Choose future times."
        if listing["starts"] and value > listing["starts"]:
            return "Meeting times for this event must be at or before its start."
    return starts


def propose_meetup(ctx: ToolContext, listing_id, invitees, times=None, title=None, message=None) -> dict:
    listing = ctx.store.listings.get(listing_id)
    if not listing or not _upcoming(ctx, listing):
        return {"error": "Choose a current listing."}
    accepted = _accepted_ids(ctx)
    people = []
    for ref in _as_list(invitees):
        person = resolve_person(ctx, ref)
        if not person or person["id"] not in accepted:
            return {"error": f"{ref!r} is not a mutual connection, so they can't be invited."}
        if person["id"] not in {p["id"] for p in people}:
            people.append(person)
    if not people:
        return {"error": "Choose at least one connection to invite."}
    if not times:
        windows = set.intersection(*(set(ctx.store.suggested_windows(ctx.actor, p["id"])) for p in people))
        times = next_options(ctx.store, listing, sorted(windows))[:3]
    starts = _validate_times(ctx, listing, _as_list(times))
    if isinstance(starts, str):
        return {"error": starts}
    title = (title or listing["title"]).strip()
    message = (message or f"Want to meet at {listing['address']} for {listing['title'].lower()}? "
                          "Pick any times that work for you.").strip()
    summary = {"listing": listing["title"], "listing_id": listing["id"], "meeting_point": listing["address"],
               "invitees": [p["name"] for p in people], "times": [fmt_time(s) for s in starts],
               "title": title, "message": message}
    args = {"actor": ctx.actor, "listing": listing["id"], "title": title, "message": message,
            "invitees": sorted(p["id"] for p in people), "starts": starts}
    return _pending("create_meetup", summary, args)


def book_listing(ctx: ToolContext, meetup_id, party) -> dict:
    try:
        party = int(party)
    except (TypeError, ValueError):
        return {"error": "Party size must be a whole number from 1 to 8."}
    try:
        m = ctx.store.meetup(ctx.actor, meetup_id)
    except RuleError as exc:
        return {"error": str(exc)}
    if m["organizer"] != ctx.actor or m["state"] != "confirmed":
        return {"error": "Only the organizer can book, and only after the meetup time is confirmed."}
    terms = ctx.store.booking_terms(m["listing"])
    max_party = terms["max_party"] if terms else 8
    if not 1 <= party <= max_party:
        return {"error": f"Party size must be from 1 to {max_party}."}
    if not terms:
        return {"error": "This listing has no simulated reservation provider."}
    if m["booking"]:
        return {"error": f"This meetup is already booked (confirmation {m['booking']['id']})."}
    if datetime.fromisoformat(m["selected"]) <= ctx.store.clock():
        return {"error": "The meeting time has already passed."}
    listing = ctx.store.listings[m["listing"]]
    summary = {"venue": f"{listing['title']}, {listing['address']}", "meetup": m["title"],
               "time": fmt_time(m["selected"]), "party_size": party,
               "total_price": price_label(ctx.store.booking_total(m["listing"], party)),
               "cancellation_terms": terms["cancellation"], "provider": terms.get("provider")}
    return _pending("book", summary, {"actor": ctx.actor, "meetup": meetup_id, "party": party})


# ── registry ──────────────────────────────────────────────────────────────────────────────────────────────────
S, I, N, B, A = "string", "integer", "number", "boolean", "array"
TOOLS: dict[str, ToolSpec] = {spec.name: spec for spec in (
    ToolSpec("search_listings", search_listings, "read",
             "Search upcoming listings by borough, activity, price ceiling, kind, NY date range and quiet.",
             {"boroughs": {"type": A, "required": False}, "activities": {"type": A, "required": False},
              "max_price": {"type": N, "required": False}, "kind": {"type": S, "required": False},
              "start": {"type": S, "required": False}, "end": {"type": S, "required": False},
              "quiet": {"type": B, "required": False}, "limit": {"type": I, "required": False}}),
    ToolSpec("get_listing", get_listing, "read", "One listing's public details.",
             {"listing_id": {"type": S, "required": True}}),
    ToolSpec("review_evidence", review_evidence, "read", "Review themes and evidence level for a listing.",
             {"listing_id": {"type": S, "required": True}}),
    ToolSpec("suggest_people", suggest_people, "read", "People to meet, by shared interests and boroughs.",
             {"interest": {"type": S, "required": False}, "limit": {"type": I, "required": False}}),
    ToolSpec("my_connections", my_connections, "read", "The signed-in user's connections and their status.", {}),
    ToolSpec("shared_times", shared_times, "read",
             "Proposed meeting times from schedules shared by you and an accepted connection.",
             {"person": {"type": S, "required": True}, "listing_id": {"type": S, "required": False}}),
    ToolSpec("my_meetups", my_meetups, "read", "Your meetups, or one meetup's detail.",
             {"meetup_id": {"type": S, "required": False}}),
    ToolSpec("propose_meetup", propose_meetup, "action",
             "Prepare (not send) a meetup invitation for mutual connections; needs user confirmation.",
             {"listing_id": {"type": S, "required": True}, "invitees": {"type": A, "required": True},
              "times": {"type": A, "required": False}, "title": {"type": S, "required": False},
              "message": {"type": S, "required": False}}),
    ToolSpec("book_listing", book_listing, "action",
             "Prepare (not make) a simulated reservation for a confirmed meetup you organise.",
             {"meetup_id": {"type": S, "required": True}, "party": {"type": I, "required": True}}),
)}

_TYPES = {S: (str,), I: (int,), N: (int, float), B: (bool,), A: (list, tuple)}
RETRIEVERS = {"search_listings", "review_evidence"}


def validate_args(name: str, args: dict) -> str | None:
    """None when args fit TOOLS[name].args, else the problem."""
    spec = TOOLS.get(name)
    if spec is None:
        return f"Unknown tool {name!r}."
    if not isinstance(args, dict):
        return "Arguments must be an object."
    unknown = sorted(set(args) - set(spec.args))
    if unknown:
        return f"Unknown argument(s) for {name}: {unknown}."
    for arg, rule in spec.args.items():
        value = args.get(arg)
        if value is None:
            if rule.get("required"):
                return f"Missing required argument {arg!r}."
            continue
        wanted = rule.get("type")
        if wanted in (I, N) and isinstance(value, bool):
            return f"Argument {arg!r} must be {wanted}."
        if wanted == A and isinstance(value, str):
            continue  # a single string is accepted as a one-item list
        if wanted in _TYPES and not isinstance(value, _TYPES[wanted]):
            return f"Argument {arg!r} must be {wanted}."
    return None


def summarize(name: str, result: dict) -> str:
    """One short line for tool_calls and span outputs. No private data."""
    if "error" in result:
        return f"error: {result['error']}"
    if "pending_action" in result:
        pa = result["pending_action"]
        return f"pending {pa['kind']} {pa['id'][:8]} (awaiting confirmation)"
    for key in ("listings", "people", "connections", "meetups", "options"):
        if key in result:
            extra = f" ({result['reason']})" if result.get("reason") else ""
            return f"{len(result[key])} {key}{extra}"
    if "themes" in result:
        return f"{result['review_count']} reviews, level {result['level']}"
    if "listing" in result:
        return f"listing {result['listing']['id']}"
    if "meetup" in result:
        return f"meetup {result['meetup']['id'][:8]} ({result['meetup']['state']})"
    return "ok"


def run_tool(ctx: ToolContext, name: str, args: dict | None = None) -> dict:
    """Validate, run inside a TOOL/RETRIEVER span, and record. Never raises for bad args or Store rules."""
    args = dict(args or {})
    started = time.perf_counter()
    result, ok = {}, False
    problem = validate_args(name, args)
    kind = "RETRIEVER" if name in RETRIEVERS else "TOOL"
    with ctx.activity.span(name, kind, {"actor": ctx.actor, **args}) as span:
        if problem:
            result = {"error": problem}
        else:
            try:
                result = TOOLS[name].fn(ctx, **args)
                ok = "error" not in result
            except RuleError as exc:
                result = {"error": str(exc)}
            except (ValueError, TypeError) as exc:
                result = {"error": f"Invalid arguments: {exc}"}
        summary = summarize(name, result)
        ctx.activity.output(span, {"ok": ok, "summary": summary})
    return {"tool": name, "args": args, "ok": ok, "summary": summary,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2), "result": result}

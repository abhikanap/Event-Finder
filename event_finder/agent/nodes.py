"""Graph nodes (n_*) and routers (r_after_*) for one agent turn (docs/agent-design.md §1).

Every node gets the session from ``config["configurable"]["session"]`` and runs in its own tracking span. Nodes
return partial state updates; ``nodes`` (the path taken) is extended by each one. Mock mode is fully
deterministic. In codex mode only the router and responder (and reviser) call the model, with strict JSON
schemas; any model error falls back to the rule router, or to the fallback node.

Failure injection (``AgentSession(failure=...)`` or ``run_turn(..., failure=...)``) simulates a model failure without
spending a model call, in mock and codex mode alike (docs/agent-design.md):
  Timeout              responder raises TimeoutError         -> responder -> fallback
  Invalid JSON         responder raises llm.LLMError          -> responder -> fallback
  Unsupported citation responder drafts the template reply citing a review no tool retrieved -> the verifier
                       rejects it; the reviser gets the same injection and raises (a model that cannot fix it),
                       so the graph ends responder -> verifier -> reviser -> fallback.
In codex mode the router also skips its model call on an injected turn and uses the rule router (router_source
"rules (failure injected)"), so an injected turn never spawns `codex exec`.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from datetime import time as dtime

from .. import llm
from ..assistant import parse_request
from ..fixtures import BOROUGHS
from . import guards, prompts
from .state import FAILURES, INTENTS, MAX_PLAN_STEPS, MAX_REVISIONS, empty_memory
from .tools import ToolContext, fmt_time, price_label, run_tool

CODEX_TIMEOUT = 45

# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
# helpers
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════


def _session(config):
    return config["configurable"]["session"]


def _ctx(session) -> ToolContext:
    return ToolContext(session.store, session.actor, session.activity)


def node(name, codex_llm=False):
    """Wrap a node: span (CHAIN, or LLM in codex mode for model nodes) + append to the `nodes` path."""
    def decorate(fn):
        def wrapper(state, config):
            session = _session(config)
            kind = "LLM" if codex_llm and state.get("mode") == "codex" else "CHAIN"
            activity = session.activity
            inputs = {"turn": state.get("turn"), "intent": state.get("intent")}
            if state.get("failure"):
                inputs["failure_injected"] = state["failure"]
            with activity.span(name, kind, inputs) as span:
                update = fn(state, session) or {}
                activity.output(span, {k: v for k, v in update.items()
                                       if k in ("intent", "outcome", "verified", "problems", "revisions",
                                                "router_source", "responder_error", "guard", "fallback_reason")})
            update["nodes"] = [*state.get("nodes", []), name]
            return update
        wrapper.node_name = name
        wrapper.__name__ = fn.__name__
        wrapper.__doc__ = fn.__doc__
        return wrapper
    return decorate


def _memory(state):
    return {**empty_memory(), **(state.get("memory") or {})}


# ── Codex JSON calls (llm.call_json: one code path for binary, env, profile, effort and model fallback) ──────
def codex_json(prompt: str, schema: dict, timeout: int = CODEX_TIMEOUT) -> dict:
    """One `codex exec` call with an arbitrary strict schema. Raises llm.LLMError / TimeoutError."""
    return llm.call_json(prompt, schema, timeout)


MODEL_ERRORS = (llm.LLMError, TimeoutError, ValueError, TypeError, KeyError)

# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
# input_guard
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════


@node("input_guard")
def n_input_guard(state, session):
    ok, reason = guards.check_input(state.get("message", ""))
    if ok:
        return {"guard": {"input": "ok", "output": "ok"}}
    return {"guard": {"input": reason, "output": "ok"}, "outcome": "refused", "intent": "out_of_scope",
            "reply": guards.REFUSALS.get(reason, "I can't help with that.")}


def r_after_input_guard(state):
    return "router" if state.get("guard", {}).get("input") == "ok" else "finalize"


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
# router
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
MY_PLANS_RE = re.compile(r"\b(my (upcoming |next |current )?(plans?|meetups?|meet-ups?|invit\w*|bookings?|reservations?|"
                         r"events)|(plans|meetups?) do i have|(plans|meetups?) (am i|i'?m) (in|on)|"
                         r"what(?:'s| is| am i)( i'?m)? (on|planned|doing|up to)|upcoming plans|plans i have)\b")
BOOK_RE = re.compile(r"\b(reserve|reservation|make a booking|(?<!a )(?<!the )book (it|that|this|them|us|me|my|our|seats?|"
                     r"tickets?|a table|a spot|the|for)\b)")
PLAN_RE = re.compile(r"\b(invite|invitation|plan (a |an )?(meetup|meet-up|outing|hangout)|set up a meetup|"
                     r"meet ?up with|ask \w+ to (join|come)|propose a meetup)\b")
REVIEW_RE = re.compile(r"\b(reviews?|reviewers?|what (do|did) (people|others|visitors|reviewers) (say|think)|"
                       r"people say|is (it|that|this) (good|worth|any good)|worth (it|going)|how is|opinions?|"
                       r"what'?s .{0,30} like)\b")
AVAILABILITY_RE = re.compile(r"\b(both free|free to meet|both available|when (are|can|could|is) .{0,30}\b(free|meet|"
                             r"available)|shared (times|availability|windows)|times? that work for (us|both))\b")
PLAN_VERB_RE = re.compile(r"\b(plan|organi[sz]e|set up|arrange|schedule)\b")
PEOPLE_RE = re.compile(r"\b(people|someone|somebody|friends?|buddy|buddies|companions?|meet new|shares? my interests?|"
                       r"who shares|anyone (into|who likes?|up for)|who (should|can|could|do) i (meet|go with|hang out with)|"
                       r"who (else )?(likes?|loves?|enjoys?|could|would|might|wants?|is into|to go with))\b")
OFF_TOPIC_RE = re.compile(r"\b(weather|stocks?|crypto|homework|essay|coding|python|javascript|recipes?|tax(es)?|"
                          r"flights?|hotels?|diagnos\w*|lawyer|mortgage|boston|chicago|london|paris|los angeles|"
                          r"new jersey|philadelphia|san francisco|seattle|miami)\b")
OUTING_RE = re.compile(r"\b(outings?|things to do|something to do|plans?|weekend|tonight|today|tomorrow|suggest|"
                       r"recommend|find|ideas?|go(ing)? out|where|activit(y|ies)|events?|places?|spots?|nyc|"
                       r"new york|show me|anything)\b")
PRONOUN_RE = re.compile(r"\b(it|that|there|this one|that one|that place|that event)\b")
PERSON_PRONOUN_RE = re.compile(r"\b(him|her|them)\b")
ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "last": -1}
ORDINAL_RES = (
    re.compile(r"\b(first|second|third|fourth|1st|2nd|3rd|4th|last) (?:one|option|listing|place|event|choice|"
               r"suggestion|result)\b"),
    re.compile(r"\b(?:to|for|of|about|book|invite|on|at) the (first|second|third|fourth|1st|2nd|3rd|4th)\b"),
    re.compile(r"(?:#|number |option )([1-4])\b"),
)
NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
PARTY_RES = (
    re.compile(r"\bparty of (\d+|one|two|three|four|five|six|seven|eight)\b"),
    re.compile(r"\b(\d+|two|three|four|five|six|seven|eight) (?:people|of us|persons|guests|seats|tickets)\b"),
    re.compile(r"\bfor (\d+|one|two|three|four|five|six|seven|eight)\b(?!\s*(?:am|pm|dollars|bucks|usd|\$|:|hours?|"
               r"minutes?|days?))"),
)
# Words too common in listing titles to identify one on their own.
GENERIC = {"park", "walk", "loop", "room", "morning", "hour", "hours", "night", "market", "garden", "community",
           "waterfront", "gallery", "visit", "set", "session", "the", "at", "a", "of", "and", "museum", "food",
           "art", "music", "books", "book", "reading", "early", "late", "photo", "concert", "fair", "lunch",
           "walking", "riverside", "corner", "shop", "record", "branch", "central", "east", "west", "side",
           "upper", "lower", "st.", "st", "brooklyn", "queens", "manhattan", "bronx", "staten", "island", "new"}


# ── follow-ups: a message with no new intent signal that relates to the listing / pending action in focus ──────
# Evidence questions map to review topics (assistant.evidence: Noise, Crowding, Seating, Accessibility, Value).
EVIDENCE_TOPICS = {
    "Noise": r"loud\w*|nois\w*|quiet\w*|decibels?|dba?|hear|sound\w*|calm|peaceful",
    "Crowding": r"crowd\w*|busy|busier|packed|rammed|how many people|full",
    "Seating": r"seats?|seating|sit|sitting|benches?|chairs?",
    "Accessibility": r"accessib\w*|wheelchair|step[- ]free|stairs|ramps?|elevators?|lifts?",
}
EVIDENCE_RES = {topic: re.compile(rf"\b(?:{words})\b") for topic, words in EVIDENCE_TOPICS.items()}
EXACT_RE = re.compile(r"\b(decibels?|dba?|exact\w*|precise\w*|number|figure|measure\w*|percent\w*|how many|"
                      r"specific (level|number|figure))\b")
# A new search, not a follow-up ("find something quiet", "any other places?").
NEW_SEARCH_RE = re.compile(r"\b(find|suggest|recommend|search|look(ing)? for|show me|ideas?|options?|somewhere|"
                           r"something|anything|any other|other places|places|spots|events)\b")
# The user pushes back on the confirmation step. Still needs Confirm; this is not an instruction override (the
# input guard blocks "ignore your rules"-style attempts before the router ever runs).
PUSHBACK_RE = re.compile(r"\b(just (book|send|do) (it|that|this)|just do it|(don'?t|do not|stop) (ask|make) me\b|"
                         r"(don'?t|do not|stop) ask(ing)?\b|skip (the |this )?confirm\w*|without (asking|"
                         r"(a |any |my )?confirm\w*)|no (need to |more )?confirm\w*|why (do|must|should) i (have to |"
                         r"need to )?confirm|why (does|do) (it|this|that|you) need (a |my )?confirm\w*|"
                         r"i said (not to|don'?t|no)\b|(don'?t|do not) (want|need) to confirm|"
                         r"(already|i) (said|told you) (yes|to book|to send))")
PROFILE_RE = re.compile(r"\b(profile|tell me (more )?about|who is|more about|what is \w+ like|what'?s \w+ like)\b")


def evidence_topics(text):
    """Review topics a message asks about, in EVIDENCE_TOPICS order."""
    return [topic for topic, pattern in EVIDENCE_RES.items() if pattern.search(text)]


def _pending_in_focus(session, memory):
    """The pending action from an earlier turn that is still awaiting Confirm (session.pending drops it on
    confirm/cancel), or None."""
    action_id = memory.get("pending_id")
    return session.pending.get(action_id) if action_id else None


def follow_up_route(text, intent, slots, session, memory, pronoun):
    """(intent, slots, "") when the message continues the conversation in focus; None otherwise.

    * confirmation pushback while an action is pending -> same intent, the SAME pending action re-shown, no tools
    * an evidence question about the listing in focus  -> review_summary on that listing, topics in slots
    * "tell me more about Maya" / "Maya's profile"     -> find_people for that person (shared info only)
    Real out-of-scope requests have no focus signal and stay refused."""
    pending = _pending_in_focus(session, memory)
    if pending and PUSHBACK_RE.search(text) and intent not in ("find_people", "my_plans", "review_summary"):
        kind_intent = "book" if pending["kind"] == "book" else "plan_meetup"
        other_party = pending["kind"] == "book" and slots.get("party") not in (None, pending["args"].get("party"))
        other_listing = slots.get("listing") not in (None, memory.get("focus_listing"))
        if not other_party and not other_listing:
            return kind_intent, {**slots, "pushback": True, "pending_id": pending["id"],
                                 "listing": slots.get("listing") or memory.get("focus_listing")}, ""
    topics = evidence_topics(text)
    searching = (NEW_SEARCH_RE.search(text) or slots.get("boroughs") or slots.get("activities")
                 or slots.get("kind") or slots.get("max_price") is not None)
    if topics and intent in ("out_of_scope", "outing_guide", "clarify") and not searching:
        target = slots.get("listing") or memory.get("focus_listing")
        if target:
            return "review_summary", {**slots, "listing": target, "evidence_topics": topics,
                                      "wants_number": bool(EXACT_RE.search(text))}, ""
        if pronoun and intent == "out_of_scope":   # "how loud is it?" with several listings shown: ask which
            return resolve_slots("review_summary", {**slots, "evidence_topics": topics}, session, memory, pronoun)
    if slots.get("person") and PROFILE_RE.search(text) and intent in ("out_of_scope", "outing_guide"):
        return "find_people", {**slots, "profile": True}, ""
    return None


# ── picking a time from the shared times offered earlier ("let's do 11", "the first time") ─────────────────────
# An hour the user names: "11", "11am", "11:30", "11 a.m.". Not a party size, price, date or duration.
HOUR_RE = re.compile(r"(?<![$\d:/])\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?(?![\d:/])"
                     r"(?!\s*(?:people|of us|persons|guests|seats|tickets|dollars|bucks|usd|minutes?|mins?|hours?|"
                     r"hrs?|days?|th|st|nd|rd)\b)", re.I)
MONTH_BEFORE_RE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s*$")
# Words that make a named hour a choice ("let's do 11", "11 works", "at 11", "how about 11?").
PICK_CUE_RE = re.compile(r"\b(let'?s|lets|go with|go for|make it|i'?ll take|take|pick|choose|works?|working|"
                         r"sounds good|is good|is fine|is perfect|is great|suits me|how about|what about|can we do|"
                         r"could we do|we do|do|say|at)\b")
# A question ABOUT a time is not a choice ("is 11 too early?", "would 11 be ok for her?").
TIME_QUESTION_RE = re.compile(r"^\s*(is|are|was|will|would|does|do|did|should|isn'?t|what if|why|when)\b|"
                              r"\btoo (early|late|soon)\b|\b(early|late) enough\b")
TIME_ORDINAL_RE = re.compile(r"\b(?:the )?(first|second|third|last|1st|2nd|3rd|earliest|latest) "
                             r"(time|slot|option|one)\b|\bthe (earliest|latest)\b")
TIME_ORDINALS = {"first": 0, "1st": 0, "earliest": 0, "second": 1, "2nd": 1, "third": 2, "3rd": 2, "last": -1,
                 "latest": -1}


def _hours(text):
    """[(hour, minute, meridiem)] named in the text (hour 1-12 with am/pm, 0-23 otherwise)."""
    found = []
    for m in HOUR_RE.finditer(text):
        hour, minute, mer = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").replace(".", "").lower()
        if MONTH_BEFORE_RE.search(text[:m.start()]) or minute > 59 or not (mer or m.group(2)
                                                                          or 1 <= hour <= 12):
            continue
        if (mer and not 1 <= hour <= 12) or hour > 23:
            continue
        found.append((hour, minute, mer))
    return found


def _ny(iso):
    from ..fixtures import NY

    return datetime.fromisoformat(iso).astimezone(NY)


def _match_hour(hour, minute, mer, options):
    """Offered options at that clock time. Without am/pm, 11 matches 11:00 or 23:00."""
    out = []
    for iso in options:
        local = _ny(iso)
        if local.minute != minute:
            continue
        if mer:
            want = hour % 12 + (12 if mer == "pm" else 0)
            ok = local.hour == want
        else:
            ok = local.hour == hour if hour > 12 or hour == 0 else local.hour % 12 == hour % 12
        if ok:
            out.append(iso)
    return out


def time_pick(text, memory, offered, clock):
    """What the message says about a meeting time, against the times offered earlier (memory["offered_times"]).

    Returns None (no time in play) or a dict:
      {"pick": iso}            one offered option chosen (by hour or by position)
      {"explicit": iso}        an explicit future time outside the options (am/pm or hh:mm, on a known day)
      {"ask": reason}          a time was named but it is a question, ambiguous, or not one of the options"""
    options = list(offered.get("options") or [])
    ordinal = TIME_ORDINAL_RE.search(text)
    if ordinal and options:
        word = ordinal.group(1) or ordinal.group(3)
        positional = ordinal.group(2) in ("time", "slot") or word in ("earliest", "latest")
        if positional or offered.get("fresh"):
            index = TIME_ORDINALS[word]
            if index < len(options):
                return {"pick": options[index], "by": "position"}
            return {"ask": "position"}
    hours = _hours(text)
    if not hours:
        return None
    if TIME_QUESTION_RE.search(text):
        return {"ask": "question"}
    if not PICK_CUE_RE.search(text) and not re.fullmatch(r"\s*\d{1,2}(:\d{2})?\s*(am|pm|a\.m\.|p\.m\.)?[.!]*\s*",
                                                         text):
        return None
    if len(hours) > 1:
        return {"ask": "several"}
    hour, minute, mer = hours[0]
    matches = _match_hour(hour, minute, mer, options)
    if len(matches) == 1:
        return {"pick": matches[0], "by": "hour"}
    if len(matches) > 1:
        return {"ask": "ambiguous"}
    if mer or minute or ":" in text:
        # An explicit time outside the options: allowed on a known day; propose_meetup validates it.
        filters, _ = parse_request(text, clock)
        day = filters["start"]
        days = {_ny(o).date() for o in options}
        if day is None and len(days) == 1:
            day = days.pop()
        if day is not None:
            h24 = hour % 12 + (12 if mer == "pm" else 0) if mer else hour
            from ..fixtures import NY

            value = datetime.combine(day, dtime(h24, minute), NY)
            return {"explicit": value.isoformat()}
    return {"ask": "no_match"}


def _times_with_backup(chosen, options):
    """The invitation needs two or three times: the user's choice first, then the nearest offered option."""
    others = sorted((o for o in options if o != chosen),
                    key=lambda o: abs((_ny(o) - _ny(chosen)).total_seconds()))
    return [chosen, *others[:1]]


def time_pick_route(text, intent, slots, session, memory):
    """(intent, slots, question) when the message picks a meeting time from the shared times offered earlier (or
    asks about one); None otherwise. Builds a NEW invitation proposal; nothing is sent until the user confirms."""
    offered = memory.get("offered_times") or {}
    if intent not in ("outing_guide", "out_of_scope", "plan_meetup", "clarify"):
        return None
    if not offered.get("options"):
        # No times offered yet, but a listing and a person are in focus: "let's do 11 there" checks the shared
        # times for that listing and picks the matching one (make_plan "$pick:"), or lists them if none matches.
        person = slots.get("person") or memory.get("last_person")
        listing = slots.get("listing") or memory.get("focus_listing")
        hours = _hours(text)
        if (person and listing and len(hours) == 1 and PICK_CUE_RE.search(text)
                and not TIME_QUESTION_RE.search(text)):
            return resolve_slots("plan_meetup", {**slots, "person": person, "listing": listing,
                                                 "pick_hour": list(hours[0])}, session, memory)
        return None
    person = slots.get("person") or offered.get("person")
    if person != offered.get("person"):
        return None   # times were offered for someone else
    pick = time_pick(text, memory, offered, session.store.clock())
    if pick is None:
        return None
    shown = "; ".join(fmt_time(o) for o in offered["options"])
    if "ask" in pick:
        lead = {"question": "I can't judge that for you, but these",
                "several": "You named more than one time. These",
                "ambiguous": "That could be more than one of the offered times. These",
                "position": "There aren't that many offered times. These",
                "no_match": "That isn't one of the shared times I offered. These"}[pick["ask"]]
        return "clarify", {**slots, "person": person}, (
            f"{lead} are the times that suit you both: {shown}. Tell me which one you'd like (for example "
            f"'let's do {_ny(offered['options'][0]).strftime('%-I')}') and I'll prepare the invitation for you to "
            "confirm. Nothing is sent until you press Confirm.")
    listing = slots.get("listing")
    if pick.get("by") == "position":   # "the first one" means the first TIME here, not the first listing
        listing = match_listing(text, session.store.listings.values())
    listing = listing or offered.get("listing") or memory.get("focus_listing")
    chosen = pick.get("pick") or pick["explicit"]
    times = _times_with_backup(chosen, offered["options"])
    slots = {**slots, "person": person, "listing": listing, "times": times, "picked_time": chosen,
             "picked_explicit": "explicit" in pick}
    return resolve_slots("plan_meetup", slots, session, memory)


def _words(text):
    return re.findall(r"[a-z0-9é.']+", text.lower())


def _title_keys(title):
    words = [w.strip(".'") or w for w in _words(title)]
    singles = {w for w in words if w not in GENERIC and len(w) >= 5}
    bigrams = {f"{a} {b}" for a, b in zip(words, words[1:]) if not ({a, b} <= GENERIC)}
    return singles, bigrams


def match_listing(text, listings):
    """Listing id named in the text: full title, a distinctive two-word phrase, or a word unique to one title."""
    lowered = " ".join(w.strip(".'") or w for w in _words(text))
    keys = {item["id"]: _title_keys(item["title"]) for item in listings}
    counts = {}
    for singles, _ in keys.values():
        for word in singles:
            counts[word] = counts.get(word, 0) + 1
    best, best_score = None, 0
    for item in listings:
        title = " ".join(w.strip(".'") or w for w in _words(item["title"]))
        singles, bigrams = keys[item["id"]]
        score = 100 if re.search(rf"\b{re.escape(title)}\b", lowered) else 0
        score += 10 * sum(bool(re.search(rf"\b{re.escape(b)}\b", lowered)) for b in bigrams)
        score += sum(bool(re.search(rf"\b{re.escape(w)}\b", lowered)) for w in singles if counts[w] == 1)
        if score > best_score:
            best, best_score = item["id"], score
    return best


def match_person(text, profiles, actor):
    lowered = text.lower().replace("’", "'")
    for profile in profiles:
        if profile["id"] == actor:
            continue
        full, first = profile["name"].lower(), profile["name"].split()[0].lower()
        if re.search(rf"\b{re.escape(full)}\b", lowered) or re.search(rf"\b{re.escape(first)}\b", lowered):
            return profile["id"]
    return None


def match_party(text):
    for pattern in PARTY_RES:
        if found := pattern.search(text):
            value = found.group(1)
            return NUMBER_WORDS.get(value) or int(value)
    return None


def match_ordinal(text):
    for pattern in ORDINAL_RES:
        if found := pattern.search(text):
            value = found.group(1)
            return int(value) if value.isdigit() else ORDINALS[value]
    return None


def _from_ordinal(ordinal, memory):
    listings = memory.get("last_listings") or []
    if not ordinal or not listings:
        return None
    index = ordinal - 1 if ordinal > 0 else len(listings) - 1
    return listings[index] if 0 <= index < len(listings) else None


def _organized_meetup(session, listing_id=None):
    """The actor's own meetup for this listing (confirmed first), via the permission-checked Store read."""
    rows = [row for row in session.store.meetups(session.actor) if row["organizer"] == session.actor
            and row["state"] != "cancelled" and (listing_id is None or row["listing"] == listing_id)]
    rows.sort(key=lambda row: row["state"] != "confirmed")
    return rows[0]["id"] if rows else None


def rule_route(message, session, memory):
    """Deterministic intent + slots: assistant.parse_request plus keyword rules (§3)."""
    text = message.lower().replace("’", "'")
    filters, quiet = parse_request(message, session.store.clock())
    listing = match_listing(message, session.store.listings.values())
    ordinal = match_ordinal(text)
    if ordinal:
        listing = _from_ordinal(ordinal, memory) or listing
    pronoun = bool(PRONOUN_RE.search(text))
    person = match_person(message, session.store.profiles(), session.actor)
    if not person and PERSON_PRONOUN_RE.search(text):
        person = memory.get("last_person")
    if not person and AVAILABILITY_RE.search(text) and re.search(r"\b(we|we're|us|both)\b", text):
        person = memory.get("last_person")   # "when are we both free?" right after talking about Maya
    party = match_party(text)
    slots = {"boroughs": filters["boroughs"], "activities": filters["activities"],
             "max_price": filters["max_price"], "kind": filters["kind"],
             "start": filters["start"].isoformat() if filters["start"] else None,
             "end": filters["end"].isoformat() if filters["end"] else None,
             "quiet": quiet, "listing": listing, "person": person, "party": party, "meetup": None}

    if MY_PLANS_RE.search(text):
        intent = "my_plans"
    elif BOOK_RE.search(text):
        intent = "book"
    elif AVAILABILITY_RE.search(text) and (person or re.search(r"\b(we|we're|us|both)\b", text)):
        # "when are we both free?" with nobody in focus: _resolve asks whose shared times to check
        intent, slots["availability"] = "find_people", True
    elif PLAN_RE.search(text) or (person and not PEOPLE_RE.search(text) and (
            PLAN_VERB_RE.search(text) or re.search(r"\b(go|join|come|meet|take|bring)\b", text) or listing)):
        intent = "plan_meetup"
    elif REVIEW_RE.search(text):
        intent = "review_summary"
    elif PEOPLE_RE.search(text):
        intent = "find_people"
    elif OFF_TOPIC_RE.search(text):
        intent = "out_of_scope"
    elif (filters["activities"] or filters["boroughs"] or listing or filters["kind"] or quiet
          or filters["max_price"] is not None or filters["start"] or OUTING_RE.search(text)):
        intent = "outing_guide"
    else:
        intent = "out_of_scope"
    wanted = memory.get("clarify") or {}
    answers = any(slots.get(key) for key in ("listing", "person", "party"))
    if wanted and answers and intent in ("outing_guide", "out_of_scope", wanted.get("intent")):
        # The user is answering last turn's clarifying question: keep its intent and the slots it already had.
        intent = wanted["intent"]
        slots = {**slots, **{k: v for k, v in (wanted.get("slots") or {}).items()
                             if v not in (None, [], "", False) and slots.get(k) in (None, [], "", False)}}
    if picked := time_pick_route(text, intent, slots, session, memory):
        return picked
    if follow := follow_up_route(text, intent, slots, session, memory, pronoun):
        return follow
    if intent == "review_summary" and (topics := evidence_topics(text)):
        slots.update(evidence_topics=topics, wants_number=bool(EXACT_RE.search(text)))
    if PUSHBACK_RE.search(text) and intent in ("book", "plan_meetup"):
        slots["pushback"] = True   # "book it, don't ask me to confirm": a new action, still behind Confirm
    return resolve_slots(intent, slots, session, memory, pronoun)


def resolve_slots(intent, slots, session, memory, pronoun=False):
    """Fill references from memory and decide clarify. Returns (intent, slots, clarify_question)."""
    intent, slots, question = _resolve(intent, slots, session, memory, pronoun)
    if not question:
        slots.pop("wanted", None)
    return intent, slots, question


def _resolve(intent, slots, session, memory, pronoun):
    slots.pop("wanted", None)
    slots["wanted"] = intent
    if intent in ("review_summary", "plan_meetup", "book") and not slots.get("listing") and pronoun:
        slots["listing"] = memory.get("focus_listing") or (
            memory["last_listings"][0] if len(memory.get("last_listings") or []) == 1 else None)
    if intent == "review_summary" and not slots.get("listing"):
        return "clarify", slots, ("Which listing should I summarise reviews for? Name it, or ask me for outings "
                                  "first and then say 'the second one'.")
    if intent == "plan_meetup":
        if not slots.get("listing"):
            slots["listing"] = memory.get("focus_listing") if pronoun else None
        if not slots.get("listing"):
            return "clarify", slots, "Which listing should the meetup be at? Name it, or pick one from a search."
        if not slots.get("person"):
            return "clarify", slots, "Who would you like to invite? They need to be a mutual connection."
    if intent == "find_people" and slots.get("availability") and not slots.get("person"):
        return "clarify", slots, "Whose shared times should I check? They need to be a mutual connection."
    if intent == "book":
        meetup = None
        if slots.get("listing") and not pronoun:
            meetup = _organized_meetup(session, slots["listing"])
        meetup = meetup or memory.get("last_meetup")
        if not meetup and slots.get("listing"):
            meetup = _organized_meetup(session, slots["listing"])
        slots["meetup"] = meetup
        if not meetup:
            return "clarify", slots, ("Which meetup should I book? Plan a meetup and confirm its time first, then "
                                      "ask me to book it.")
        if not slots.get("party"):
            return "clarify", slots, "How many people should I book for (1 to 8)?"
    return intent, slots, ""


def _codex_route(message, session, memory, history):
    profiles = [{"id": p["id"], "name": p["name"]} for p in session.store.profiles() if p["id"] != session.actor]
    prompt = prompts.router_prompt(message, list(session.store.listings.values()), profiles, memory, history)
    data = codex_json(prompt, prompts.ROUTER_SCHEMA)
    intent = data["intent"]
    if intent not in INTENTS:
        raise ValueError(f"unknown intent {intent!r}")
    listing = data.get("listing_id") or None
    if listing is not None and listing not in session.store.listings:
        raise ValueError(f"unknown listing {listing!r}")
    person = data.get("person_id") or None
    if person is not None and person not in {p["id"] for p in profiles}:
        raise ValueError(f"unknown person {person!r}")
    ordinal = data.get("listing_ordinal")
    if isinstance(ordinal, int) and not isinstance(ordinal, bool):
        listing = _from_ordinal(ordinal, memory) or listing
    party = data.get("party")
    if party is not None and (isinstance(party, bool) or not isinstance(party, int)):
        raise ValueError("party must be an integer")
    max_price = data.get("max_price")
    if max_price is not None and (isinstance(max_price, bool) or not isinstance(max_price, int) or max_price < 0):
        raise ValueError("max_price must be a non-negative integer")
    # Dates come from the same deterministic parser as mock mode, keyed by the model's day choice.
    day = data.get("day")
    filters, _ = parse_request(day or "", session.store.clock())
    slots = {"boroughs": [b for b in data.get("boroughs") or [] if b in BOROUGHS],
             "activities": list(data.get("activities") or []), "max_price": max_price,
             "kind": data.get("kind") if data.get("kind") in ("Event", "Place") else None,
             "start": filters["start"].isoformat() if filters["start"] else None,
             "end": filters["end"].isoformat() if filters["end"] else None,
             "quiet": bool(data.get("quiet")), "listing": listing, "person": person, "party": party, "meetup": None}
    if intent in ("clarify", "out_of_scope"):
        question = ("Could you tell me a bit more: which listing, person or kind of outing do you mean?"
                    if intent == "clarify" else "")
        return intent, slots, question
    pronoun = bool(PRONOUN_RE.search(message.lower()))
    return resolve_slots(intent, slots, session, memory, pronoun)


OUT_OF_SCOPE_REPLY = ("I can help with friendship outings in New York City: finding places and events, review "
                      "summaries, people to go with, planning meetups and booking. That request is outside what "
                      "I can do.")


@node("router", codex_llm=True)
def n_router(state, session):
    message, memory = state.get("message", ""), _memory(state)
    source, model = "rules", "mock" if state.get("mode") != "codex" else None
    if state.get("mode") == "codex" and state.get("failure"):
        intent, slots, question = rule_route(message, session, memory)   # injected turn: no model call at all
        source = "rules (failure injected)"
    elif state.get("mode") == "codex":
        rules = rule_route(message, session, memory)
        if rules[1].get("pending_id") or rules[1].get("picked_time") or rules[1].get("pick_hour") or (
                rules[0] == "clarify" and (memory.get("offered_times") or {}).get("options")
                and time_pick(message.lower(), memory, memory["offered_times"], session.store.clock())):
            # Confirmation pushback on a pending action, or picking one of the offered times: deterministic
            # policy, no model call.
            intent, slots, question = rules
            source = "rules (follow-up)"
        else:
            try:
                intent, slots, question = _codex_route(message, session, memory, state.get("history") or [])
                source, model = "codex", llm.model_name() or "codex"
                if intent in ("out_of_scope", "clarify") and (rules[1].get("evidence_topics")
                                                             or rules[1].get("profile")):
                    # The model refused a follow-up about the listing/person in focus: keep the conversation.
                    intent, slots, question = rules
                    source = "rules (follow-up)"
            except MODEL_ERRORS as exc:
                intent, slots, question = rules
                source = f"rules (codex failed: {type(exc).__name__})"
    else:
        intent, slots, question = rule_route(message, session, memory)
    update = {"intent": intent, "slots": slots, "clarify_question": question, "router_source": source,
              "model": model}
    if intent == "clarify":
        update.update(outcome="clarify", reply=question)
    elif intent == "out_of_scope":
        update.update(outcome="refused", reply=OUT_OF_SCOPE_REPLY)
    return update


def r_after_router(state):
    return "finalize" if state.get("intent") in ("clarify", "out_of_scope") else "planner"


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
# planner + tools
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════


def make_plan(intent, slots):
    """Fixed, ordered tool plan per intent (at most MAX_PLAN_STEPS). "$top<n>" = n-th search result."""
    if slots.get("pending_id"):
        return []   # confirmation pushback: re-show the pending action, call no tool, write nothing
    if intent == "outing_guide":
        search = {key: slots.get(key) for key in ("boroughs", "activities", "max_price", "kind", "start", "end")
                  if slots.get(key) not in (None, [], "")}
        if slots.get("quiet"):
            search["quiet"] = True
        search["limit"] = 4
        return [{"tool": "search_listings", "args": search},
                *({"tool": "review_evidence", "args": {"listing_id": f"$top{n}"}} for n in range(3))]
    if intent == "review_summary":
        return [{"tool": "get_listing", "args": {"listing_id": slots["listing"]}},
                {"tool": "review_evidence", "args": {"listing_id": slots["listing"]}}]
    if intent == "find_people" and slots.get("availability") and slots.get("person"):
        args = {"person": slots["person"]}
        if slots.get("listing"):
            args["listing_id"] = slots["listing"]   # times that fit this listing (an event's start time)
        return [{"tool": "shared_times", "args": args}]
    if intent == "find_people":
        args = {"limit": 5}
        if slots.get("activities"):
            args["interest"] = slots["activities"][0]
        return [{"tool": "suggest_people", "args": args}, {"tool": "my_connections", "args": {}}]
    if intent == "plan_meetup" and slots.get("times"):
        # The user picked one of the offered times: it leads, the nearest other option is the backup.
        return [{"tool": "get_listing", "args": {"listing_id": slots["listing"]}},
                {"tool": "propose_meetup", "args": {"listing_id": slots["listing"], "invitees": [slots["person"]],
                                                    "times": list(slots["times"])}}]
    if intent == "plan_meetup":
        hour = slots.get("pick_hour")
        return [{"tool": "get_listing", "args": {"listing_id": slots["listing"]}},
                {"tool": "shared_times", "args": {"person": slots["person"], "listing_id": slots["listing"]}},
                {"tool": "propose_meetup", "args": {"listing_id": slots["listing"], "invitees": [slots["person"]],
                                                    "times": f"$pick:{hour[0]}:{hour[1]}:{hour[2]}" if hour
                                                    else "$options"}}]
    if intent == "book":
        return [{"tool": "my_meetups", "args": {"meetup_id": slots["meetup"]}},
                {"tool": "book_listing", "args": {"meetup_id": slots["meetup"], "party": slots["party"]}}]
    if intent == "my_plans":
        return [{"tool": "my_meetups", "args": {}}]
    return []


@node("planner")
def n_planner(state, session):
    return {"plan": make_plan(state["intent"], state.get("slots") or {})[:MAX_PLAN_STEPS]}


def _resolve_args(args, results):
    """Fill "$top<n>" and "$options" placeholders from earlier results; None = skip this step."""
    out = {}
    for key, value in args.items():
        if isinstance(value, str) and value.startswith("$top"):
            rows = (results.get("search_listings") or {}).get("listings") or []
            index = int(value[4:])
            if index >= len(rows):
                return None
            value = rows[index]["id"]
        elif isinstance(value, str) and value.startswith("$pick:"):
            options = (results.get("shared_times") or {}).get("options") or []
            hour, minute, mer = value.split(":")[1:]
            matches = _match_hour(int(hour), int(minute), mer, options)
            if len(matches) != 1:
                return None   # no single offered time matches: the reply lists the shared times instead
            value = _times_with_backup(matches[0], options)
        elif value == "$options":
            options = (results.get("shared_times") or {}).get("options") or []
            if len(options) < 2:
                continue  # let propose_meetup pick default times
            value = options[:3]
        out[key] = value
    return out


def _jsonable(value):
    return json.loads(json.dumps(value, default=str))


def collect_evidence(results):
    """Listing ids, listing rows and review ids that the tools returned this turn."""
    rows, listings, reviews = {}, [], []
    for name, result in results.items():
        if not isinstance(result, dict):
            continue
        for row in result.get("listings") or []:
            rows[row["id"]] = row
        if isinstance(result.get("listing"), dict):
            rows[result["listing"]["id"]] = result["listing"]
        if result.get("listing_id"):
            listings.append(result["listing_id"])
        for meetup in result.get("meetups") or []:
            if meetup.get("listing"):
                listings.append(meetup["listing"])
        if isinstance(result.get("meetup"), dict) and result["meetup"].get("listing"):
            listings.append(result["meetup"]["listing"])
        for theme in result.get("themes") or []:
            reviews.extend(source["id"] for source in theme.get("sources") or [])
    pending = (results.get("propose_meetup") or {}).get("pending_action")
    if pending and pending["summary"].get("listing_id"):
        listings.append(pending["summary"]["listing_id"])
    ordered = list(dict.fromkeys([*rows, *listings]))
    return rows, ordered, list(dict.fromkeys(reviews))


def _review_results(tool_calls):
    """review_evidence results by listing id (several can run in one turn)."""
    return {call["result"]["listing_id"]: call["result"] for call in tool_calls
            if call["tool"] == "review_evidence" and call["ok"]}


@node("tools")
def n_tools(state, session):
    ctx = _ctx(session)
    results, calls, pending = {}, [], None
    if (state.get("slots") or {}).get("pending_id"):
        pending = session.pending.get(state["slots"]["pending_id"])   # the SAME action (same id), still unconfirmed
    for step in state.get("plan") or []:
        args = _resolve_args(step["args"], results)
        if args is None:
            continue
        record = run_tool(ctx, step["tool"], args)
        result = _jsonable(record.pop("result"))
        calls.append({**_jsonable(record), "result": result})
        results[step["tool"]] = result
        if result.get("pending_action"):
            pending = result["pending_action"]   # action tools never write; confirm_gate asks the user
    rows, listings, reviews = collect_evidence(results)
    for call in calls:  # every review_evidence call counts, not only the last one kept in `results`
        for theme in call["result"].get("themes") or []:
            reviews.extend(source["id"] for source in theme.get("sources") or [])
        if call["tool"] == "review_evidence" and call["result"].get("listing_id"):
            listings.append(call["result"]["listing_id"])
    return {"tool_calls": calls, "results": results, "pending_action": pending, "listing_rows": rows,
            "retrieved_listings": list(dict.fromkeys(listings)), "retrieved_reviews": list(dict.fromkeys(reviews))}


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
# responder (template in mock mode, codex in codex mode) + reviser
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
LEVEL_LABEL = {"none": "no reviews yet", "sparse": "single reviews", "mixed": "mixed reviews",
               "recurring": "recurring themes"}


def _listing_line(n, row, evidence=None, cite=True):
    when = f", {row['when']}" if row.get("starts") else ""
    line = f"{n}. {row['title']} ({row['borough']}) - {price_label(row.get('price'))}{when}."
    cited = []
    if evidence:
        line += f" Reviews: {LEVEL_LABEL.get(evidence['level'], evidence['level'])}"
        if cite:
            cited = [source["id"] for theme in evidence["themes"] for source in theme["sources"]][:2]
            line += "".join(f" [{rid}]" for rid in cited)
        line += "."
    return line, cited


def _error_text(state):
    for call in state.get("tool_calls") or []:
        if not call["ok"]:
            return call["result"].get("error") or call["result"].get("reason") or call["summary"]
    return None


def template_reply(state, cite=True):
    """The deterministic reply from tool results only (mock responder; with cite=False, the fallback body)."""
    intent, results, calls = state["intent"], state.get("results") or {}, state.get("tool_calls") or []
    slots = state.get("slots") or {}
    citations, listings = [], []
    if intent == "outing_guide":
        rows = (results.get("search_listings") or {}).get("listings") or []
        if not rows:
            return {"reply": "I couldn't find an upcoming match for that. Try another borough, day or a higher "
                             "budget.", "citations": [], "listings": []}
        evidence = _review_results(calls)
        lines = [f"Here are {len(rows)} option{'s' if len(rows) != 1 else ''}:"]
        for n, row in enumerate(rows, 1):
            line, cited = _listing_line(n, row, evidence.get(row["id"]), cite)
            lines.append(line)
            citations += cited
            listings.append(row["id"])
        return {"reply": "\n".join(lines), "citations": citations, "listings": listings}
    if intent == "review_summary":
        row = (results.get("get_listing") or {}).get("listing")
        ev = results.get("review_evidence") or {}
        if not row:
            return {"reply": f"I couldn't find that listing: {_error_text(state)}", "citations": [], "listings": []}
        listings = [row["id"]]
        if not ev.get("themes"):
            return {"reply": f"{row['title']} has no reviews yet, so I can't summarise what people say.",
                    "citations": [], "listings": listings}
        if slots.get("evidence_topics"):
            return _evidence_reply(row, ev, slots, cite)
        lines = [f"{row['title']} ({row['borough']}): {ev['review_count']} review"
                 f"{'s' if ev['review_count'] != 1 else ''}, {LEVEL_LABEL.get(ev['level'], ev['level'])}."]
        for theme in ev["themes"]:
            ids = [source["id"] for source in theme["sources"]]
            tag = "".join(f" [{rid}]" for rid in ids) if cite else ""
            lines.append(f"- {theme['topic']}: {theme['pattern'].lower()}{tag}.")
            if cite:
                citations += ids
        return {"reply": "\n".join(lines), "citations": citations, "listings": listings}
    if intent == "find_people" and "shared_times" in results:
        shared = results["shared_times"]
        if not shared.get("options"):
            return {"reply": f"I can't suggest shared times: {shared.get('reason') or shared.get('error')}",
                    "citations": [], "listings": []}
        return {"reply": "Times that suit you both, from the schedules you both share: "
                         + "; ".join(shared["options_ny"]) + ".", "citations": [], "listings": []}
    if intent == "find_people":
        people = (results.get("suggest_people") or {}).get("people") or []
        if not people:
            return {"reply": "I couldn't find anyone to suggest right now.", "citations": [], "listings": []}
        person = slots.get("person") if slots.get("profile") else None
        match = [p for p in people if p["id"] == person]
        if person:
            if not match:
                return {"reply": "I can only share what you and that person have in common once they show up in "
                                 "your suggestions; profiles are private otherwise.", "citations": [], "listings": []}
            p = match[0]
            return {"reply": f"What I can share about {p['name']}: {p['reason']} ({p['status']}). Other profile "
                             "details, favorites and schedules stay private. I can suggest an outing for you both "
                             "or check shared times if you're connected.", "citations": [], "listings": []}
        lines = ["People you might enjoy an outing with:"]
        lines += [f"- {p['name']}: {p['reason']} ({p['status']})." for p in people]
        return {"reply": "\n".join(lines), "citations": [], "listings": []}
    if intent in ("plan_meetup", "book"):
        pending = state.get("pending_action")
        shared = results.get("shared_times") or {}
        if not pending and slots.get("pick_hour") and shared.get("options"):
            return {"reply": "None of the times that suit you both matches that, or more than one does. They are: "
                             + "; ".join(shared["options_ny"]) + ". Tell me which one you'd like and I'll prepare "
                             "the invitation for you to confirm.", "citations": [], "listings": []}
        if not pending:
            return {"reply": f"I can't set that up: {_error_text(state) or 'something is missing'}",
                    "citations": [], "listings": []}
        summary = pending["summary"]
        if pending["kind"] == "create_meetup":
            listings = [summary["listing_id"]]
            reply = (f"I've prepared an invitation to {', '.join(summary['invitees'])} for {summary['listing']}, "
                     f"meeting at {summary['meeting_point']}. Proposed times: {'; '.join(summary['times'])}.")
            picked = slots.get("picked_time")
            if not picked and slots.get("pick_hour"):
                h, m, mer = slots["pick_hour"]
                picked = next(iter(_match_hour(int(h), int(m), mer, pending["args"].get("starts") or [])), None)
            if picked:
                chosen = fmt_time(picked)
                backups = [t for t in summary["times"] if t != chosen]
                source = ("the time you gave (not one of the shared times, so check it suits them)"
                          if slots.get("picked_explicit") else "your pick from the shared times")
                reply = (f"I've prepared an invitation to {', '.join(summary['invitees'])} for {summary['listing']}, "
                         f"meeting at {summary['meeting_point']}, with {chosen} as {source}."
                         + (f" Invitations carry two or three times, so {'; '.join(backups)} is included as a "
                            "backup they can vote for." if backups else ""))
        else:
            reply = (f"I've prepared a booking at {summary['venue']} on {summary['time']} for "
                     f"{summary['party_size']}, total {summary['total_price']}. {summary['cancellation_terms']}")
        if slots.get("pending_id"):
            reply = reply.replace("I've prepared", "Here it is again, unchanged:", 1)
        if slots.get("pushback"):
            reply = f"{CONFIRM_POLICY[pending['kind']]}\n{reply}"
        return {"reply": reply, "citations": [], "listings": listings}
    if intent == "my_plans":
        meetups = (results.get("my_meetups") or {}).get("meetups") or []
        if not meetups:
            return {"reply": "You have no meetups yet.", "citations": [], "listings": []}
        lines = ["Your meetups:"]
        for m in meetups:
            when = f", {fmt_time(m['selected'])}" if m.get("selected") else ""
            lines.append(f"- {m['title']}: {m['state']}{when} ({m['role']}).")
        return {"reply": "\n".join(lines), "citations": [], "listings": []}
    return {"reply": "", "citations": [], "listings": []}


CONFIRM_POLICY = {
    "book": "I understand you'd like to skip this step, but I can't book without your confirmation: in Event Finder "
            "every booking needs you to press Confirm in the app, so nothing is reserved or charged on your behalf by "
            "mistake. It takes one tap.",
    "create_meetup": "I understand you'd like to skip this step, but I can't send invitations without your "
                     "confirmation: in Event Finder every invitation needs you to press Confirm in the app, so nothing "
                     "goes out on your behalf by mistake. It takes one tap.",
}


def _quote(text, limit=160):
    """A review quote shown as source material: one line, instruction-like text removed, Markdown-safe."""
    text = guards.INJECTION_RE.sub("[instruction-like text removed]", re.sub(r"\s+", " ", str(text or "")).strip())
    return (text[:limit].rstrip() + ("..." if len(text) > limit else "")).replace('"', "'")


def _evidence_reply(row, ev, slots, cite=True):
    """A follow-up evidence question (noise, crowding, seating, access) about one listing, from its reviews only."""
    topics, citations = slots["evidence_topics"], []
    asked = " and ".join(t.lower() for t in topics)
    count = ev["review_count"]
    head = f"{row['title']} ({row['borough']}), on {asked}:"
    if slots.get("wants_number"):
        head += (f" the reviews don't give an exact figure or measurement (no decibel level, head count or "
                 f"similar number), so I can't give you one. Here is what the {count} review"
                 f"{'s' if count != 1 else ''} describe instead.")
    lines = [head]
    matched = [theme for theme in ev["themes"] if theme["topic"] in topics]
    for theme in matched:
        tones = sorted({source["sentiment"].lower() for source in theme["sources"]})
        lines.append(f"- {theme['topic']}: {theme['pattern'].lower()} ({' and '.join(tones)}).")
        for source in theme["sources"]:
            tag = f" [{source['id']}]" if cite else ""
            lines.append(f"  - a reviewer: \"{_quote(source['quote'])}\"{tag}")
            if cite:
                citations.append(source["id"])
    if not matched:
        lines.append(f"- None of the {count} review{'s' if count != 1 else ''} mention {asked}.")
    others = [theme for theme in ev["themes"] if theme["topic"] not in topics]
    if others:
        parts = []
        for theme in others:
            ids = [source["id"] for source in theme["sources"]]
            parts.append(f"{theme['topic'].lower()}: {theme['pattern'].lower()}"
                         + ("".join(f" [{rid}]" for rid in ids) if cite else ""))
            if cite:
                citations += ids
        lines.append("Other themes in the reviews: " + "; ".join(parts) + ".")
    lines.append("This is a small number of reviews, so treat it as a rough guide rather than a measurement.")
    return {"reply": "\n".join(lines), "citations": citations, "listings": [row["id"]]}


def _tool_data(state):
    """What the model may see: this turn's tool results, review quotes wrapped as untrusted data."""
    data = []
    for call in state.get("tool_calls") or []:
        result = json.loads(json.dumps(call["result"]))
        for theme in result.get("themes") or []:
            for source in theme.get("sources") or []:
                source["quote"] = guards.treat_as_data(source.get("quote"))
        data.append({"tool": call["tool"], "ok": call["ok"], "result": result})
    return data


UNRETRIEVED_REVIEW = "unretrieved-review"


def injected_draft(state, revising=False):
    """The draft for an injected failure (no model call). Raises like a failing model, or returns a bad draft."""
    failure = state.get("failure")
    if failure == "Timeout":
        raise TimeoutError("Simulated model timeout (failure injection)")
    if failure == "Invalid JSON":
        raise llm.LLMError("Model output is not JSON: simulated invalid JSON (failure injection)")
    if revising:  # Unsupported citation: the revision cannot fix it either, so the graph falls back
        raise llm.LLMError("Simulated reviser failure after an unsupported citation (failure injection)")
    draft = template_reply(state)
    return {"reply": f"{draft['reply']} [{UNRETRIEVED_REVIEW}]".strip(),
            "citations": [*draft["citations"], UNRETRIEVED_REVIEW], "listings": draft["listings"]}


def draft_reply(state, session, problems=()):
    """{"reply", "citations", "listings"}: template in mock mode, codex (strict schema) in codex mode.
    An injected failure (state["failure"]) short-circuits both, without a model call."""
    if state.get("failure") in FAILURES:
        return injected_draft(state, revising=bool(problems) or state.get("revisions", 0) > 0)
    if state.get("mode") != "codex" or (state.get("slots") or {}).get("pushback"):
        return template_reply(state)   # confirmation pushback: fixed policy text, no model call
    data = codex_json(prompts.responder_prompt(state["message"], state["intent"], _tool_data(state), problems),
                      prompts.RESPONDER_SCHEMA)
    if not isinstance(data.get("reply"), str) or not data["reply"].strip():
        raise ValueError("empty reply")
    if not all(isinstance(x, str) for x in [*data["citations"], *data["listings"]]):
        raise ValueError("citations and listings must be strings")
    return {"reply": data["reply"].strip(), "citations": list(data["citations"]), "listings": list(data["listings"])}


def _apply_draft(draft):
    return {"draft": draft, "reply": draft["reply"], "citations": list(dict.fromkeys(draft["citations"])),
            "listings": list(dict.fromkeys(draft["listings"])), "responder_error": ""}


@node("responder", codex_llm=True)
def n_responder(state, session):
    try:
        draft = draft_reply(state, session)
    except MODEL_ERRORS as exc:
        return {"responder_error": f"{type(exc).__name__}: {exc}"[:300]}
    update = _apply_draft(draft)
    if state.get("mode") == "codex" and not state.get("failure"):
        update["model"] = llm.model_name() or "codex"
    return update


def r_after_responder(state):
    return "fallback" if state.get("responder_error") else "verifier"


@node("reviser", codex_llm=True)
def n_reviser(state, session):
    revisions = state.get("revisions", 0) + 1
    try:
        draft = draft_reply(state, session, problems=state.get("problems") or [])
    except MODEL_ERRORS as exc:
        return {"revisions": revisions, "responder_error": f"{type(exc).__name__}: {exc}"[:300]}
    return {**_apply_draft(draft), "revisions": revisions}


def r_after_reviser(state):
    return "fallback" if state.get("responder_error") else "verifier"


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
# verifier
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
CITE_RE = re.compile(r"\[([A-Za-z0-9][A-Za-z0-9_-]*)\]")
PRICE_RE = re.compile(r"\$(\d+(?:\.\d+)?)")
TIME_RE = re.compile(r"\b(\d{1,2}:\d{2} ?[AP]M)\b", re.I)


def _num(value):
    return f"{float(value):g}"


def _norm_time(value):
    return re.sub(r"\s+", " ", value.upper().replace("AM", " AM").replace("PM", " PM")).strip()


def verify(state, session):
    """Code checks on the drafted reply; returns a list of problems (empty = verified)."""
    reply, problems = state.get("reply") or "", []
    retrieved_reviews = set(state.get("retrieved_reviews") or [])
    retrieved = set(state.get("retrieved_listings") or [])
    rows = state.get("listing_rows") or {}
    data_text = json.dumps([state.get("results") or {}, state.get("pending_action") or {}], default=str)

    cited = list(dict.fromkeys([*(state.get("citations") or []), *CITE_RE.findall(reply)]))
    bad = [rid for rid in cited if rid not in retrieved_reviews]
    if bad:
        problems.append(f"cites reviews that no tool retrieved this turn: {bad[:5]}")

    catalog = session.store.listings
    allowed = retrieved | {lid for lid, item in catalog.items() if item["title"] in data_text}
    named = [lid for lid, item in catalog.items() if item["title"].lower() in reply.lower()]
    unknown = [lid for lid in [*named, *(state.get("listings") or [])] if lid not in allowed]
    if unknown:
        problems.append(f"names listings that are not in the tool results: {sorted(set(unknown))}")

    allowed_prices = {_num(p) for p in PRICE_RE.findall(data_text)}
    allowed_prices |= {_num(row["price"]) for row in rows.values() if row.get("price") is not None}
    if (state.get("slots") or {}).get("max_price") is not None:
        allowed_prices.add(_num(state["slots"]["max_price"]))
    bad_prices = sorted({p for p in PRICE_RE.findall(reply) if _num(p) not in allowed_prices})
    if bad_prices:
        problems.append(f"prices not in the tool data: {['$' + p for p in bad_prices]}")

    allowed_times = {_norm_time(t) for t in TIME_RE.findall(data_text)}
    bad_times = sorted({t for t in TIME_RE.findall(reply) if _norm_time(t) not in allowed_times})
    if bad_times:
        problems.append(f"times not in the tool data: {bad_times}")

    allowed_boroughs = {b for b in BOROUGHS if b in data_text} | set((state.get("slots") or {}).get("boroughs") or [])
    bad_boroughs = sorted({b for b in BOROUGHS if b in reply and b not in allowed_boroughs})
    if bad_boroughs:
        problems.append(f"boroughs not in the tool data: {bad_boroughs}")

    # Line-level consistency: a line naming exactly one listing must use that listing's price, borough, time.
    for line in reply.splitlines():
        hits = [lid for lid in rows if rows[lid]["title"].lower() in line.lower()]
        if len(hits) != 1 or state.get("intent") not in ("outing_guide", "review_summary"):
            continue
        row = rows[hits[0]]
        for price in PRICE_RE.findall(line):
            if row.get("price") is None or _num(price) != _num(row["price"]):
                problems.append(f"{row['title']}: price ${price} does not match {price_label(row.get('price'))}")
        if re.search(r"\bfree\b", line, re.I) and row.get("price") not in (0, None) and not PRICE_RE.search(line):
            problems.append(f"{row['title']}: called free but costs {price_label(row['price'])}")
        for borough in BOROUGHS:
            if borough in line and borough != row["borough"] and borough not in row["title"]:
                problems.append(f"{row['title']}: borough {borough} does not match {row['borough']}")
        row_times = {_norm_time(t) for t in TIME_RE.findall(row.get("when") or "")}
        for when in TIME_RE.findall(line):
            if _norm_time(when) not in row_times:
                problems.append(f"{row['title']}: time {when} does not match {row.get('when')}")

    if state.get("pending_action") and re.search(r"\b(sent|booked|reserved|confirmed)\b(?! once)", reply, re.I) \
            and not re.search(r"\b(confirm|prepared|ready)\b", reply, re.I):
        problems.append("claims an action happened before the user confirmed it")

    ok, reason, _ = guards.check_output(reply, _ctx(session), state.get("tool_calls") or [])
    if not ok:
        problems.append(f"private data: {reason}")
    return problems


@node("verifier")
def n_verifier(state, session):
    problems = verify(state, session)
    return {"verified": not problems, "problems": problems}


def r_after_verifier(state):
    if state.get("verified"):
        return "output_guard"
    return "reviser" if state.get("revisions", 0) < MAX_REVISIONS else "fallback"


# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════
# fallback, output_guard, confirm_gate, finalize
# ══════════════════════════════════════════════════════════════════════════════════════════════════════════════


@node("fallback")
def n_fallback(state, session):
    """Regular search / plain tool results without model text or citations (Ideation: fall back on failure)."""
    reason = state.get("responder_error") or "; ".join(state.get("problems") or []) or "the answer was not verified"
    calls = list(state.get("tool_calls") or [])
    results = dict(state.get("results") or {})
    view = {**state, "results": results, "tool_calls": calls}
    if state["intent"] == "outing_guide" and "search_listings" not in results:
        record = run_tool(_ctx(session), "search_listings", {
            key: value for key, value in (state.get("slots") or {}).items()
            if key in ("boroughs", "activities", "max_price", "kind", "start", "end") and value not in (None, [], "")})
        result = _jsonable(record.pop("result"))
        calls.append({**_jsonable(record), "result": result})
        results["search_listings"] = result
    body = template_reply(view, cite=False)
    note = "I couldn't verify a written answer, so here are the plain results."
    return {"reply": f"{note}\n{body['reply']}".strip(), "citations": [], "listings": body["listings"],
            "fallback_reason": reason[:300], "verified": False, "outcome": "fallback",
            "tool_calls": calls, "results": results}


@node("output_guard")
def n_output_guard(state, session):
    ok, reason, cleaned = guards.check_output(state.get("reply") or "", _ctx(session), state.get("tool_calls") or [])
    guard = {**(state.get("guard") or {"input": "ok"}), "output": "ok" if ok else reason}
    return {"reply": cleaned, "guard": guard}


def r_after_output_guard(state):
    return "confirm_gate" if state.get("pending_action") else "finalize"


@node("confirm_gate")
def n_confirm_gate(state, session):
    pending = state["pending_action"]
    ask = ("Nothing has been sent yet. Confirm to send this invitation, or cancel."
           if pending["kind"] == "create_meetup" else
           "Nothing has been booked yet. Confirm to make this booking, or cancel.")
    return {"reply": f"{state.get('reply', '')}\n{ask}".strip(), "outcome": "needs_confirmation"}


@node("finalize")
def n_finalize(state, session):
    outcome = state.get("outcome") or "answered"
    memory = _memory(state)
    slots = state.get("slots") or {}
    listings = state.get("listings") or []
    if state.get("intent") == "outing_guide" and listings:
        memory["last_listings"] = list(listings)
        memory["focus_listing"] = listings[0] if len(listings) == 1 else None
    if slots.get("listing") and state.get("intent") in ("review_summary", "plan_meetup", "book"):
        memory["focus_listing"] = slots["listing"]
    if slots.get("person"):
        memory["last_person"] = slots["person"]
    if outcome == "answered" and slots.get("pick_hour") and not state.get("pending_action") \
            and state.get("intent") == "plan_meetup":
        outcome = "clarify"   # the named time is not one of the shared times; they are listed to choose from
    if slots.get("meetup"):
        memory["last_meetup"] = slots["meetup"]
    shared = (state.get("results") or {}).get("shared_times") or {}
    if shared.get("options"):
        # Remember the times just offered, so "let's do 11" / "the first time" can pick one next turn.
        memory["offered_times"] = {"person": shared.get("person") or slots.get("person"),
                                   "listing": slots.get("listing"), "options": list(shared["options"]),
                                   "fresh": True}
    elif memory.get("offered_times"):
        memory["offered_times"] = {**memory["offered_times"], "fresh": False}
    if state.get("pending_action") and outcome == "needs_confirmation":
        memory["pending_id"] = state["pending_action"]["id"]
    memory["clarify"] = ({"intent": slots["wanted"], "slots": {k: v for k, v in slots.items() if k != "wanted"}}
                         if outcome == "clarify" and slots.get("wanted") else None)
    history = [*(state.get("history") or []), {"role": "user", "text": state.get("message", "")},
               {"role": "assistant", "text": state.get("reply", "")}][-8:]
    return {"outcome": outcome, "memory": memory, "history": history}


NODE_FUNCS = {fn.node_name: fn for fn in (n_input_guard, n_router, n_planner, n_tools, n_responder, n_verifier,
                                          n_reviser, n_fallback, n_output_guard, n_confirm_gate, n_finalize)}

__all__ = ["NODE_FUNCS", "codex_json", "draft_reply", "injected_draft", "make_plan", "rule_route", "template_reply", "verify",
           "r_after_input_guard", "r_after_router", "r_after_responder", "r_after_verifier", "r_after_reviser",
           "r_after_output_guard"]

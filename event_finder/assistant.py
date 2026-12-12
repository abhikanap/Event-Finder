"""A deterministic mock model (or, optionally, your Codex subscription) behind retrieve, validate, fall back."""
import re
import time
from datetime import timedelta

from . import llm
from .fixtures import BOROUGHS, INTERESTS, REVIEWS, local_slot, upcoming_saturday


# Words that map onto the five interest keys. Kept as plain regexes so the mock stays deterministic.
ACTIVITY_PATTERNS = {
    "Walking": r"\b(walk\w*|park|hik(e|es|ing)|stroll\w*|trails?|gardens?)\b",
    "Art": r"\b(art|galler\w*|museum\w*|exhibit\w*|sketch\w*|murals?)\b",
    "Food": r"\b(food|caf[eé]|coffee|dumplings?|market food|brunch|baker\w*|tacos?|eat)\b",
    "Books": r"\b(book\w*|reading|librar\w*|poetry|poems?)\b",
    "Music": r"\b(music|acoustic|concert\w*|jazz|gigs?|bands?|singalong\w*|sing-along\w*|choirs?|live)\b",
}
# "cheap" with no number means at most this many dollars (a judgement call for the demo, documented in tests).
CHEAP_MAX_PRICE = 15
_BUDGET_PATTERNS = (
    # "under $10", "less than $10", "below 10 dollars", "max $10", "no more than $10"
    r"(?:under|up to|at most|budget of|less than|below|max(?:imum)?|no more than)\s*\$?(\d+)",
    # "$10 or less", "10 dollars or under", "$10 max"
    r"\$?(\d+)\s*(?:dollars?\s*)?(?:or (?:less|under|below)|max\b)",
)


def parse_budget(text):
    """Dollar ceiling from the request, 0 for "free", None when no cost limit was given.

    "less than $10" and "below $10" are read as "at most $10": prices are whole dollars in the
    seed data and people rarely mean to exclude the round number they named.
    """
    if re.search(r"\bfree\b", text):
        return 0
    for pattern in _BUDGET_PATTERNS:
        if match := re.search(pattern, text):
            return int(match.group(1))
    if re.search(r"\b(cheap|inexpensive|affordable|budget)\b", text):
        return CHEAP_MAX_PRICE
    return None


def parse_request(question, now):
    text = question.lower()
    boroughs = [borough for borough in BOROUGHS if borough.lower() in text]
    activities = [interest for interest in INTERESTS if re.search(ACTIVITY_PATTERNS[interest], text)]
    max_price = parse_budget(text)
    kind = "Event" if re.search(r"\bevents?\b", text) else None
    saturday = upcoming_saturday(now)
    start = end = None
    if "saturday" in text:
        start = end = saturday
    elif "sunday" in text:
        start = end = saturday + timedelta(days=1)
    elif "weekend" in text:
        start, end = saturday, saturday + timedelta(days=1)
    return {"boroughs": boroughs, "activities": activities, "max_price": max_price, "kind": kind,
            "start": start, "end": end}, bool(re.search(r"\b(quiet|peaceful|calm)\b", text))


def evidence(item_id):
    reviews = REVIEWS.get(item_id, [])
    themes = {}
    for review_id, topic, polarity, quote in reviews:
        themes.setdefault(topic, []).append({"id": review_id, "sentiment": polarity, "quote": quote})
    return [{"topic": topic,
             "pattern": "Mixed" if len({entry["sentiment"] for entry in entries}) > 1
             else "Recurring" if len(entries) > 1 else "Single review",
             "sources": entries} for topic, entries in themes.items()]


EVIDENCE_BADGES = {"none": "No reviews yet", "sparse": "Single review", "mixed": "Mixed", "recurring": "Recurring"}


def evidence_level(item_id):
    """How much review support a listing has: none, sparse (no theme repeats), mixed or recurring.

    Mixed wins over recurring so disagreement is always flagged.
    """
    reviews = REVIEWS.get(item_id, [])
    patterns = {theme["pattern"] for theme in evidence(item_id)}
    level = ("none" if not reviews else "mixed" if "Mixed" in patterns
             else "recurring" if "Recurring" in patterns else "sparse")
    return {"review_count": len(reviews), "level": level}


def evidence_badge(info):
    if info["level"] == "sparse" and info["review_count"] > 1:
        return f"Sparse · {info['review_count']} reviews, no repeated theme"
    return EVIDENCE_BADGES[info["level"]]


def unknowns(item):
    """Facts the listing does not give, so the answer can say so instead of guessing."""
    gaps = []
    if item.get("price") is None:
        gaps.append("price unknown")
    if not item.get("starts"):
        gaps.append("no schedule")
    if not item.get("access"):
        gaps.append("no accessibility info")
    return gaps


def mock_response(rows, failure):
    if failure == "Timeout":
        raise TimeoutError("Simulated model timeout")
    if failure == "Unsupported citation":
        return [{"id": rows[0]["id"], "citations": ["unretrieved-review"]}]
    return [{"id": row["id"], "citations": [review[0] for review in REVIEWS.get(row["id"], [])]} for row in rows]


def model_evidence(rows):
    """What the real model may see: the retrieved rows' reviews and nothing else."""
    return {row["id"]: [{"id": rid, "topic": topic, "sentiment": polarity, "quote": quote}
                        for rid, topic, polarity, quote in REVIEWS.get(row["id"], [])] for row in rows}


def _draft(rows, question, failure, mode, activity):
    """The "LLM" step. Returns (draft, model). Injected failures never spend a model call."""
    if mode != "codex":
        with activity.span("mock_responder", "LLM", {"candidate_count": len(rows), "mode": "mock"}) as span:
            draft = mock_response(rows, failure)
            activity.output(span, {"recommendations": draft})
        return draft, "mock"
    with activity.span("codex_responder", "LLM", {"candidate_count": len(rows), "mode": "codex",
                                                  "question_length": len(question)}) as span:
        started = time.perf_counter()
        try:
            draft = (mock_response(rows, failure) if failure != "None"
                     else llm.respond(rows, model_evidence(rows), question))
        finally:
            latency = round(time.perf_counter() - started, 2)
            model = llm.model_name() or "codex"
            if span is not None:
                try:
                    span.set_attributes({"event_finder.mode": "codex", "event_finder.model": model,
                                         "event_finder.latency_s": latency, "mlflow.llm.model": model})
                except Exception:  # tracking must never break the assistant
                    pass
        activity.output(span, {"recommendations": draft, "model": model, "mode": "codex", "latency_s": latency})
    return draft, model


def citation_problem(draft, sources):
    """None when every item is a retrieved listing (once) citing only that listing's reviews, else why not."""
    if not isinstance(draft, list) or not draft:
        return "the model recommended nothing"
    seen = set()
    for item in draft:
        if not isinstance(item, dict) or not isinstance(item.get("citations"), list):
            return "malformed recommendation"
        if item.get("id") not in sources:
            return f"listing {item.get('id')!r} was not retrieved"
        if item["id"] in seen:
            return f"listing {item['id']!r} recommended twice"
        if not set(item["citations"]) <= sources[item["id"]]:
            extra = sorted(map(str, set(item["citations"]) - sources[item["id"]]))
            return f"{item['id']!r} cites reviews that are not its own: {extra[:3]}"
        seen.add(item["id"])
    return None


def recommend(store, actor, question, activity, failure="None", mode=None):
    """mode: "mock" or "codex" (default: EVENT_FINDER_LLM, else mock)."""
    mode = mode if mode in llm.MODES else llm.mode()

    def turn():
        filters, quiet = parse_request(question, store.clock())
        profile = store.profile(actor)
        if not filters["boroughs"]:
            filters["boroughs"] = profile["boroughs"]
        with activity.span("retrieve_listings", "RETRIEVER",
                           {"boroughs": filters["boroughs"], "activities": filters["activities"],
                            "max_price": filters["max_price"], "quiet": quiet}) as span:
            rows = store.search(**filters, interests=profile["interests"])
            if quiet:
                rows = [row for row in rows if row["quiet"]]
            # Prefer listings with review evidence when the regular ranking ties (stable sort keeps
            # the store order otherwise: events first, earliest, matching interests, title).
            now, interests = store.clock(), profile["interests"]
            rows = sorted(rows, key=lambda row: (row["kind"] != "Event", row["starts"] or now,
                                                 row["activity"] not in interests, not REVIEWS.get(row["id"])))
            rows = rows[:4]
            activity.output(span, {"listing_ids": [row["id"] for row in rows]})
        base = {"mode": mode, "model": None}
        if not rows:
            return {"outcome": "no_matches", "grounded": True, "rows": [], "filters": filters,
                    "evidence": {}, "unknowns": {}, **base}
        info = {"evidence": {row["id"]: evidence_level(row["id"]) for row in rows},
                "unknowns": {row["id"]: unknowns(row) for row in rows}}
        model = None
        try:
            draft, model = _draft(rows, question, failure, mode, activity)
            with activity.span("validate_citations", "CHAIN") as span:
                sources = {row["id"]: {r[0] for r in REVIEWS.get(row["id"], [])} for row in rows}
                problem = citation_problem(draft, sources)
                activity.output(span, {"validated": problem is None, **({"problem": problem} if problem else {})})
                if problem:
                    raise ValueError(f"Unsupported evidence: {problem}")
        except (TimeoutError, ValueError, TypeError, KeyError, llm.LLMError) as exc:
            reason = f"{type(exc).__name__}: {exc}"[:300]
            return {"outcome": "fallback", "grounded": False, "rows": rows, "filters": filters, **info,
                    "mode": mode, "model": model or (llm.model_name() if mode == "codex" else "mock"),
                    "fallback_reason": reason}
        row_lookup = {row["id"]: row for row in rows}
        # grounded = every citation is a retrieved record; coverage = how many rows have any citation at all.
        coverage = sum(bool(item["citations"]) for item in draft) / len(draft)
        result = {"outcome": "recommended", "grounded": True,
                  "rows": [row_lookup[item["id"]] for item in draft], "filters": filters,
                  "evidence_coverage": coverage, **info, "mode": mode, "model": model}
        reasons = {item["id"]: item["reason"] for item in draft if isinstance(item.get("reason"), str) and item["reason"]}
        if reasons:  # only model output that passed validation is ever shown
            result["reasons"] = reasons
        return result

    result = activity.action("outing_guide", turn, {"mode": mode, "request_length": len(question)})
    activity.feedback("grounded", result["grounded"])
    if "evidence_coverage" in result:
        activity.feedback("evidence_coverage", result["evidence_coverage"])
    return result


def next_options(store, listing, windows=()):
    now = store.clock()
    starts = listing["starts"]
    saturday = upcoming_saturday(now)
    mapped_hours = {"Weekend mornings": (0, 10), "Weekend afternoons": (0, 14), "Weekday evenings": (2, 18)}
    if starts:
        choices = [starts - timedelta(minutes=90), starts - timedelta(minutes=45), starts]
    else:
        offset, hour = next((mapped_hours[name] for name in windows if name in mapped_hours), (0, 10))
        day = saturday + timedelta(days=offset)
        choices = [local_slot(day, hour + add) for add in (0, 1, 2)]
    return [choice.isoformat() for choice in choices if choice > now]


def invitation_draft(store, actor, other, listing, activity):
    def draft():
        with activity.span("shared_availability", "TOOL") as span:
            windows = store.suggested_windows(actor, other)
            options = next_options(store, listing, windows)
            activity.output(span, {"option_count": len(options), "shared_window_count": len(windows)})
        return {"outcome": "draft", "title": listing["title"],
                "message": f"Want to meet at {listing['address']} for {listing['title'].lower()}? Pick any times that work for you.",
                "choices": options, "has_overlap": bool(windows)}

    return activity.action("draft_invitation", draft, {"listing_id": listing["id"]})

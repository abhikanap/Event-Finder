"""Synthetic listings, review evidence, and people used by the app and scenarios.

Source-adapter pattern: seed records live in data/*.json (synthetic demo data) and are
imported here into the shapes the store and assistant expect.
"""
import json
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
BOROUGHS = ("Brooklyn", "Manhattan", "Queens", "Bronx", "Staten Island")
INTERESTS = ("Walking", "Art", "Food", "Books", "Music")
WINDOWS = ("Weekend mornings", "Weekend afternoons", "Weekday evenings")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def _load(name):
    with open(DATA_DIR / name, encoding="utf-8") as handle:
        return json.load(handle)


_PEOPLE_RECORDS = _load("people.json")

PEOPLE = {
    person["id"]: (person["name"], person["bio"], tuple(person["boroughs"]),
                   tuple(person["interests"]), tuple(person["windows"]))
    for person in _PEOPLE_RECORDS
}

# Optional per-person privacy/budget seed values. Missing keys keep the historical
# defaults (discoverable, schedule sharing on, no budget) so older data files still load.
PEOPLE_SETTINGS = {
    person["id"]: {
        "discoverable": bool(person.get("discoverable", True)),
        "schedule_share": bool(person.get("schedule_share", True)),
        "budget": person.get("budget"),
    }
    for person in _PEOPLE_RECORDS
}

# Listing names, event schedules, ratings, and reviews are fictional demo records.
LISTINGS = _load("listings.json")

REVIEWS = {listing: [tuple(review) for review in reviews] for listing, reviews in _load("reviews.json").items()}


def upcoming_saturday(now):
    """The Saturday the demo plans for, as a New York date.

    Deliberately returns NEXT Saturday when ``now`` is already a Saturday ((5 - 5) % 7 is 0,
    so ``or 7`` kicks in): on a Saturday the useful planning target is the coming weekend,
    which keeps every "this Saturday" event in the future whatever the time of day.
    """
    day = now.astimezone(NY).date()
    return day + timedelta(days=(5 - day.weekday()) % 7 or 7)


def local_slot(day, hour):
    return datetime.combine(day, time(hour), NY).astimezone(timezone.utc)


def event_day(item, now):
    """New York date an event runs on.

    Upcoming events (day_offset >= 0) are laid out from the planning Saturday. Archived
    events (negative day_offset) are anchored to today's New York date, so ``-7`` is a week
    ago and is always in the past, even on a Saturday when the planning Saturday is a week out.
    """
    anchor = now.astimezone(NY).date() if item["day_offset"] < 0 else upcoming_saturday(now)
    return anchor + timedelta(days=item["day_offset"])


def listing_catalog(now):
    return {
        item["id"]: {
            **item,
            "starts": local_slot(event_day(item, now), item["hour"]) if item["kind"] == "Event" else None,
        }
        for item in LISTINGS
    }

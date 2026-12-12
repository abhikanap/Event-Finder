# Data model

The SQLite schema is the `SCHEMA` string in [`event_finder/store.py`](../event_finder/store.py). The database
is `runs/event_finder.db`; set `EVENT_FINDER_DB` to use a different file. `Store()` creates the tables
(`CREATE TABLE IF NOT EXISTS`) and seeds the demo profiles each time it opens (`Store._seed`, `INSERT OR IGNORE`,
so existing rows and edits are kept). `Store.reset()` (the sidebar's **Reset demo data**) deletes every row in
every table, child tables first, and runs the same seed, so the result is identical to a brand-new database.
`Store.profiles()` lists every profile, decoded like `Store.profile()`, ordered by name.

## Seed data

| Seed | Source | Notes |
| --- | --- | --- |
| Profiles | `data/people.json` → `fixtures.PEOPLE` | name, bio, boroughs, interests, availability windows |
| Profile settings | `data/people.json` → `fixtures.PEOPLE_SETTINGS` | optional per person: `discoverable` (default true), `schedule_share` (default true), `budget` (default none). Seeded examples: **omar** is not discoverable, **tom** does not share his schedule, **priya** has a budget of 20 |
| Favorite | `Store._seed` | alex has saved the archived `past` event, so the "past event" state is visible from the start |
| Listings | `data/listings.json` → `fixtures.LISTINGS` | in memory, not in SQLite (see below) |
| Reviews | `data/reviews.json` → `fixtures.REVIEWS` | in memory; the assistant may cite only these |

Missing settings keys fall back to the defaults, so an older `people.json` without them still loads.

**Listings and reviews are not tables.** They are synthetic seed data in `data/*.json`, loaded by
`event_finder/fixtures.py` into memory (`Store.listings`, `REVIEWS`). Database rows refer to a listing by its
stable text ID (`park`, `market`, `music`, …). Event start times are calculated each time the catalogue loads
(`fixtures.event_day`), from each event's `day_offset` and `hour`:

- **Upcoming events** (`day_offset >= 0`) are laid out from the planning Saturday, `upcoming_saturday(now)`. On a
  Saturday that is *next* Saturday, so "this Saturday" events are always in the future.
- **Archived events** (`day_offset < 0`, the `past` and `queens-past-gig` listings) are anchored to *today's* New York
  date, so `-7` is always a week ago and the event is always in the past, even on a Saturday when the planning
  Saturday is a week away. Search hides them and meetups cannot be created for them.

`Store(path, now=..., catalog_at=...)` takes a clock and an optional catalogue time; scenarios, tests and evals pass
a fixed clock (Wednesday 9 Dec 2026, 10:00 New York) so results do not depend on the day they run.

```mermaid
erDiagram
    PROFILE ||--o{ FAVORITE : saves
    PROFILE ||--o{ CONNECTION : "first / second / requester"
    PROFILE ||--o{ BLOCK : "actor / target"
    PROFILE ||--o{ MEETUP : organizes
    PROFILE ||--o{ INVITATION : receives
    MEETUP ||--|{ OPTION : proposes
    MEETUP ||--o{ INVITATION : includes
    INVITATION ||--o{ BALLOT : "votes (one row per selected time)"
    OPTION ||--o{ BALLOT : receives
    MEETUP ||--o| BOOKING : "simulated reservation"

    PROFILE {
        text id PK
        text name
        text bio
        text boroughs "JSON list"
        text interests "JSON list"
        text availability "JSON list"
        integer budget "nullable"
        integer discoverable "0/1"
        integer schedule_share "0/1"
    }
    FAVORITE {
        text actor PK,FK
        text listing PK "seed listing id"
    }
    CONNECTION {
        text first PK,FK "smaller id of the pair"
        text second PK,FK "larger id of the pair"
        text requester FK
        integer accepted "0/1"
    }
    BLOCK {
        text actor PK,FK
        text target PK,FK
    }
    MEETUP {
        text id PK "the action_id (idempotent send)"
        text organizer FK
        text listing "seed listing id"
        text title
        text message
        text state "polling | confirmed | cancelled"
        text selected "confirmed option start, nullable"
    }
    OPTION {
        text meetup PK,FK
        text starts PK "ISO-8601 UTC"
    }
    INVITATION {
        text meetup PK,FK
        text actor PK,FK
        text response "Pending | Accepted | Declined"
        text rsvp "Going | Maybe | Can't go, nullable"
    }
    BALLOT {
        text meetup PK,FK
        text actor PK,FK
        text starts PK,FK
    }
    BOOKING {
        text id PK "DEMO-XXXXXXXX"
        text meetup FK "unique"
        integer party "1 to 8"
    }
```

## Constraints in the schema

| Rule | How |
| --- | --- |
| One favorite per person and listing | `PRIMARY KEY (actor, listing)` and `INSERT OR IGNORE` |
| One connection per pair, in either direction | the pair is sorted before it is stored: `PRIMARY KEY (first, second)` |
| Blocks are separate records, so they work between people who never connected | `block` table with `PRIMARY KEY (actor, target)`, checked in both directions |
| Valid meetup states only | `CHECK (state IN ('polling', 'confirmed', 'cancelled'))` |
| No duplicate time options | `PRIMARY KEY (meetup, starts)` on `option` |
| One invitation per person and meetup | `PRIMARY KEY (meetup, actor)` on `invitation` |
| A ballot belongs to an invitation, and its times come from the same meetup | composite foreign keys `(meetup, actor) → invitation`, `(meetup, starts) → option` |
| One booking per meetup | `meetup TEXT UNIQUE` on `booking` |
| Foreign keys enforced | `PRAGMA foreign_keys = ON` on every connection |

A **ballot** is the set of `ballot` rows for one `(meetup, actor)`. A new vote replaces the old ones inside one
transaction. Votes (availability) and RSVPs (attendance) are stored separately, as the spec requires.

## Rules enforced in code (`store.py`)

- **Access:** only the organizer and the invitees can see a meetup. A block hides it even from an invitee. Every
  read checks this, including direct links.
- **Create:** you need a current listing (not a past event), a title, at least one invitee who is a mutual
  connection, and 2 or 3 different future times. For an event, every time must be at or before the event start.
- **Idempotent send:** `create_meetup(..., action_id=...)` with the same ID and the same plan returns the existing
  meetup. The same ID with a different plan is refused.
- **Vote:** only accepted invitees can vote, only while the meetup is polling, and only for proposed times.
  Declining deletes the person's ballot.
- **Confirm:** only the organizer can confirm, only an open poll, only a future option (ties are allowed). The
  selected time is saved and voting closes in one transaction.
- **RSVP:** only accepted invitees, only after confirmation.
- **Cancel:** only the organizer. Invitees see the cancelled state.
- **Booking (simulated):** only the organizer, after confirmation, for a party of 1 to the listing's `max_party`,
  and only for a listing with a `booking` object in `data/listings.json` (`provider`, `price_per_person`,
  `max_party`, `cancellation`; today only `music`). `Store.booking_terms(listing)`, `is_bookable(listing)` and
  `booking_total(listing, party)` read it, and the UI and the agent use them. Repeating the request returns the same
  code. A different party size is refused.
- **Times:** stored as UTC ISO-8601 strings and shown in `America/New_York`.

## The agent and the database

The agent ([agent.md](agent.md)) adds **no tables**. Two things matter for the data model:

- **Pending actions are not stored.** When the agent proposes a meetup or a booking, `propose_meetup` /
  `book_listing` only build a `pending_action` dict that lives in the `AgentSession` (in memory, per conversation).
  Nothing reaches SQLite until the user confirms. A cancelled or abandoned proposal leaves no trace in the database,
  and restarting the app forgets it.
- **`action_id` is the idempotency key.** The pending action's `id` (a uuid hex) is passed to
  `create_meetup(..., action_id=id)` on confirm and becomes the meetup's primary key (`meetup.id`). A second confirm
  with the same ID and the same plan returns the existing meetup without writing; the same ID with a different plan
  raises `RuleError("This confirmation was already used for a different plan.")`. Bookings are idempotent through
  `booking.meetup UNIQUE`: the same party size returns the same `DEMO-…` code.

The agent's conversation memory (last listings, focus listing, last person, last meetup, a pending clarifying
question, recent messages) is held by LangGraph's in-memory `MemorySaver`, keyed by the session ID, not in SQLite.

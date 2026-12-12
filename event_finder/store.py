"""SQLite state and shared application rules for the Streamlit app and scenarios."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .fixtures import NY, PEOPLE, PEOPLE_SETTINGS, listing_catalog


class RuleError(ValueError):
    """An application rule prevents the requested action."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS profile (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, bio TEXT NOT NULL,
    boroughs TEXT NOT NULL, interests TEXT NOT NULL, availability TEXT NOT NULL,
    budget INTEGER, discoverable INTEGER NOT NULL, schedule_share INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS favorite (
    actor TEXT REFERENCES profile(id), listing TEXT NOT NULL, PRIMARY KEY (actor, listing)
);
CREATE TABLE IF NOT EXISTS connection (
    first TEXT REFERENCES profile(id), second TEXT REFERENCES profile(id),
    requester TEXT REFERENCES profile(id), accepted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (first, second)
);
CREATE TABLE IF NOT EXISTS block (
    actor TEXT REFERENCES profile(id), target TEXT REFERENCES profile(id), PRIMARY KEY (actor, target)
);
CREATE TABLE IF NOT EXISTS meetup (
    id TEXT PRIMARY KEY, organizer TEXT NOT NULL REFERENCES profile(id), listing TEXT NOT NULL,
    title TEXT NOT NULL, message TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'polling',
    selected TEXT, CHECK (state IN ('polling', 'confirmed', 'cancelled'))
);
CREATE TABLE IF NOT EXISTS option (
    meetup TEXT REFERENCES meetup(id), starts TEXT NOT NULL, PRIMARY KEY (meetup, starts)
);
CREATE TABLE IF NOT EXISTS invitation (
    meetup TEXT REFERENCES meetup(id), actor TEXT REFERENCES profile(id),
    response TEXT NOT NULL DEFAULT 'Pending', rsvp TEXT, PRIMARY KEY (meetup, actor)
);
CREATE TABLE IF NOT EXISTS ballot (
    meetup TEXT, actor TEXT, starts TEXT,
    PRIMARY KEY (meetup, actor, starts),
    FOREIGN KEY (meetup, actor) REFERENCES invitation(meetup, actor),
    FOREIGN KEY (meetup, starts) REFERENCES option(meetup, starts)
);
CREATE TABLE IF NOT EXISTS booking (
    id TEXT PRIMARY KEY, meetup TEXT UNIQUE NOT NULL REFERENCES meetup(id), party INTEGER NOT NULL
);
"""


class Store:
    def __init__(self, path, now=None, catalog_at=None):
        self.path = Path(path)
        self.clock = now or (lambda: datetime.now(timezone.utc))
        self.listings = listing_catalog(catalog_at or self.clock())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.tx() as db:
            db.executescript(SCHEMA)
            self._seed(db)

    # Child tables first, so foreign keys never point at a deleted row.
    TABLES = ("booking", "ballot", "invitation", "option", "meetup", "block", "connection", "favorite", "profile")

    @staticmethod
    def _seed(db):
        """Insert the demo profiles (with PEOPLE_SETTINGS) and the seeded favorite; existing rows are kept."""
        db.executemany(
            "INSERT OR IGNORE INTO profile VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(key, name, bio, json.dumps(boroughs), json.dumps(interests), json.dumps(availability),
              PEOPLE_SETTINGS.get(key, {}).get("budget"),
              int(PEOPLE_SETTINGS.get(key, {}).get("discoverable", True)),
              int(PEOPLE_SETTINGS.get(key, {}).get("schedule_share", True)))
             for key, (name, bio, boroughs, interests, availability) in PEOPLE.items()],
        )
        db.execute("INSERT OR IGNORE INTO favorite VALUES ('alex', 'past')")

    def reset(self):
        """Delete every row in every table, then re-seed exactly as a new Store does."""
        with self.tx(write=True) as db:
            for table in self.TABLES:
                db.execute(f"DELETE FROM {table}")
            self._seed(db)

    def profiles(self):
        """Every demo profile (decoded like profile()), ordered by display name."""
        with self.tx() as db:
            ids = [row["id"] for row in db.execute("SELECT id FROM profile ORDER BY name, id")]
            return [self._profile(db, key) for key in ids]

    @contextmanager
    def tx(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _profile(db, actor):
        row = db.execute("SELECT * FROM profile WHERE id = ?", (actor,)).fetchone()
        if row is None:
            raise RuleError("Unknown demo profile.")
        return {**dict(row), **{key: json.loads(row[key]) for key in ("boroughs", "interests", "availability")}}

    def profile(self, actor):
        with self.tx() as db:
            return self._profile(db, actor)

    def save_profile(self, actor, name, boroughs, interests, availability, budget, discoverable, schedule_share):
        if not name.strip():
            raise RuleError("Enter a display name.")
        with self.tx(write=True) as db:
            self._profile(db, actor)
            db.execute(
                """UPDATE profile SET name=?, boroughs=?, interests=?, availability=?, budget=?,
                   discoverable=?, schedule_share=? WHERE id=?""",
                (name.strip(), json.dumps(boroughs), json.dumps(interests), json.dumps(availability),
                 budget, discoverable, schedule_share, actor),
            )

    def search(self, boroughs=(), activities=(), max_price=None, kind=None, start=None, end=None, interests=()):
        now = self.clock()
        choices = []
        for item in self.listings.values():
            if boroughs and item["borough"] not in boroughs or activities and item["activity"] not in activities:
                continue
            if kind and item["kind"] != kind or max_price is not None and (item["price"] is None or item["price"] > max_price):
                continue
            if item["starts"]:
                day = item["starts"].astimezone(NY).date()
                if item["starts"] <= now or start and day < start or end and day > end:
                    continue
            choices.append(item)
        return sorted(choices, key=lambda item: (
            item["kind"] != "Event", item["starts"] or now, item["activity"] not in interests, item["title"],
        ))

    def favorites(self, actor):
        with self.tx() as db:
            return {row["listing"] for row in db.execute("SELECT listing FROM favorite WHERE actor=?", (actor,))}

    def favorite(self, actor, listing, save=True):
        if listing not in self.listings:
            raise RuleError("Unknown listing.")
        with self.tx(write=True) as db:
            if save:
                db.execute("INSERT OR IGNORE INTO favorite VALUES (?, ?)", (actor, listing))
            else:
                db.execute("DELETE FROM favorite WHERE actor=? AND listing=?", (actor, listing))

    @staticmethod
    def _blocked(db, a, b):
        return db.execute(
            "SELECT 1 FROM block WHERE (actor=? AND target=?) OR (actor=? AND target=?)", (a, b, b, a),
        ).fetchone() is not None

    def people(self, actor):
        with self.tx() as db:
            me = self._profile(db, actor)
            result = []
            for row in db.execute("SELECT id FROM profile WHERE id != ?", (actor,)):
                other = self._profile(db, row["id"])
                if self._blocked(db, actor, other["id"]):
                    continue
                pair = tuple(sorted((actor, other["id"])))
                connection = db.execute("SELECT * FROM connection WHERE first=? AND second=?", pair).fetchone()
                if not other["discoverable"] and not connection:
                    continue
                shared = sorted(set(me["interests"]) & set(other["interests"]))
                boroughs = sorted(set(me["boroughs"]) & set(other["boroughs"]))
                overlap = set(me["availability"]) & set(other["availability"]) if me["schedule_share"] and other["schedule_share"] else set()
                state = "Connect"
                if connection:
                    state = "Connected" if connection["accepted"] else "Requested" if connection["requester"] == actor else "Accept request"
                result.append({"id": other["id"], "name": other["name"], "bio": other["bio"],
                               "shared": shared, "boroughs": boroughs, "state": state,
                               "score": (len(shared), len(boroughs), len(overlap))})
            return sorted(result, key=lambda item: item["score"], reverse=True)

    def connect(self, actor, other):
        if actor == other:
            raise RuleError("Choose another demo profile.")
        with self.tx(write=True) as db:
            profile = self._profile(db, other)
            if self._blocked(db, actor, other):
                raise RuleError("This connection is unavailable.")
            pair = tuple(sorted((actor, other)))
            existing = db.execute("SELECT * FROM connection WHERE first=? AND second=?", pair).fetchone()
            if not existing:
                if not profile["discoverable"]:
                    raise RuleError("This profile is not discoverable.")
                db.execute("INSERT INTO connection (first, second, requester) VALUES (?, ?, ?)", (*pair, actor))
                return "Requested"
            if existing["accepted"]:
                return "Connected"
            if existing["requester"] == actor:
                return "Requested"
            db.execute("UPDATE connection SET accepted=1 WHERE first=? AND second=?", pair)
            return "Connected"

    def block(self, actor, other):
        with self.tx(write=True) as db:
            db.execute("INSERT OR IGNORE INTO block VALUES (?, ?)", (actor, other))

    def _require_connection(self, db, actor, other):
        pair = tuple(sorted((actor, other)))
        row = db.execute("SELECT accepted FROM connection WHERE first=? AND second=?", pair).fetchone()
        if not row or not row["accepted"] or self._blocked(db, actor, other):
            raise RuleError("A current mutual connection is required.")

    def suggested_windows(self, actor, other):
        with self.tx() as db:
            self._require_connection(db, actor, other)
            a, b = self._profile(db, actor), self._profile(db, other)
            if not a["schedule_share"] or not b["schedule_share"]:
                return []
            return sorted(set(a["availability"]) & set(b["availability"]))

    def create_meetup(self, actor, listing, title, message, invitees, starts, action_id=None):
        action_id = action_id or uuid4().hex
        starts = sorted(set(starts))
        invitees = sorted(set(invitees))
        record = self.listings.get(listing)
        with self.tx(write=True) as db:
            prior = db.execute("SELECT * FROM meetup WHERE id=?", (action_id,)).fetchone()
            if prior:
                old_starts = [row[0] for row in db.execute("SELECT starts FROM option WHERE meetup=? ORDER BY starts", (action_id,))]
                old_invitees = [row[0] for row in db.execute("SELECT actor FROM invitation WHERE meetup=? ORDER BY actor", (action_id,))]
                if (prior["organizer"], prior["listing"], prior["title"], prior["message"], old_starts, old_invitees) == (
                    actor, listing, title.strip(), message.strip(), starts, invitees,
                ):
                    return action_id
                raise RuleError("This confirmation was already used for a different plan.")
            if not record or record["starts"] and record["starts"] <= self.clock():
                raise RuleError("Choose a current listing.")
            if not title.strip() or not invitees or len(starts) not in (2, 3):
                raise RuleError("Enter a title, connections to invite, and two or three different times.")
            decoded = [datetime.fromisoformat(start) for start in starts]
            if any(start.tzinfo is None or start <= self.clock() for start in decoded):
                raise RuleError("Choose future times.")
            if record["starts"] and any(start > record["starts"] for start in decoded):
                raise RuleError("Meeting times for this event must be at or before its start.")
            for invitee in invitees:
                self._require_connection(db, actor, invitee)
            db.execute("INSERT INTO meetup (id, organizer, listing, title, message) VALUES (?, ?, ?, ?, ?)",
                       (action_id, actor, listing, title.strip(), message.strip()))
            db.executemany("INSERT INTO option VALUES (?, ?)", [(action_id, start) for start in starts])
            db.executemany("INSERT INTO invitation (meetup, actor) VALUES (?, ?)", [(action_id, person) for person in invitees])
        return action_id

    def _visible(self, db, actor, meetup):
        row = db.execute("SELECT * FROM meetup WHERE id=?", (meetup,)).fetchone()
        invited = db.execute("SELECT * FROM invitation WHERE meetup=? AND actor=?", (meetup, actor)).fetchone()
        if not row or (row["organizer"] != actor and (not invited or self._blocked(db, actor, row["organizer"]))):
            raise RuleError("This meetup is unavailable to this profile.")
        return row, invited

    def meetup(self, actor, meetup):
        with self.tx() as db:
            row, invited = self._visible(db, actor, meetup)
            options = db.execute(
                """SELECT option.starts, COUNT(ballot.actor) AS votes FROM option LEFT JOIN ballot
                   ON option.meetup=ballot.meetup AND option.starts=ballot.starts
                   WHERE option.meetup=? GROUP BY option.starts ORDER BY option.starts""", (meetup,),
            )
            invites = db.execute(
                """SELECT profile.name, invitation.response, invitation.rsvp FROM invitation
                   JOIN profile ON profile.id=invitation.actor WHERE meetup=? ORDER BY profile.name""", (meetup,),
            )
            ballot = db.execute("SELECT starts FROM ballot WHERE meetup=? AND actor=?", (meetup, actor))
            booking = db.execute("SELECT * FROM booking WHERE meetup=?", (meetup,)).fetchone()
            return {**dict(row), "options": [dict(o) for o in options], "invites": [dict(i) for i in invites],
                    "invitation": dict(invited) if invited else None, "ballot": [b[0] for b in ballot],
                    "booking": dict(booking) if booking else None}

    def meetups(self, actor):
        with self.tx() as db:
            rows = db.execute(
                """SELECT DISTINCT meetup.* FROM meetup LEFT JOIN invitation ON meetup.id=invitation.meetup
                   WHERE organizer=? OR invitation.actor=? ORDER BY meetup.rowid DESC""", (actor, actor),
            )
            return [dict(row) for row in rows if row["organizer"] == actor or not self._blocked(db, actor, row["organizer"])]

    def respond(self, actor, meetup, response):
        with self.tx(write=True) as db:
            row, invite = self._visible(db, actor, meetup)
            if not invite or row["state"] == "cancelled" or response not in ("Accepted", "Declined"):
                raise RuleError("This invitation cannot be updated.")
            db.execute("UPDATE invitation SET response=?, rsvp=NULL WHERE meetup=? AND actor=?", (response, meetup, actor))
            if response == "Declined" and row["state"] == "polling":
                db.execute("DELETE FROM ballot WHERE meetup=? AND actor=?", (meetup, actor))

    def vote(self, actor, meetup, starts):
        with self.tx(write=True) as db:
            row, invite = self._visible(db, actor, meetup)
            options = {option[0] for option in db.execute("SELECT starts FROM option WHERE meetup=?", (meetup,))}
            if not invite or invite["response"] != "Accepted" or row["state"] != "polling":
                raise RuleError("Only accepted invitees can vote while the poll is open.")
            if not starts or not set(starts) <= options:
                raise RuleError("Vote for one or more proposed times.")
            db.execute("DELETE FROM ballot WHERE meetup=? AND actor=?", (meetup, actor))
            db.executemany("INSERT INTO ballot VALUES (?, ?, ?)", [(meetup, actor, time) for time in set(starts)])

    def confirm(self, actor, meetup, starts):
        with self.tx(write=True) as db:
            row, _ = self._visible(db, actor, meetup)
            if row["organizer"] != actor or row["state"] != "polling":
                raise RuleError("Only the organizer can confirm an open poll.")
            option = db.execute("SELECT 1 FROM option WHERE meetup=? AND starts=?", (meetup, starts)).fetchone()
            if not option or datetime.fromisoformat(starts) <= self.clock():
                raise RuleError("Choose a future option from this poll.")
            db.execute("UPDATE meetup SET state='confirmed', selected=? WHERE id=?", (starts, meetup))

    def cancel(self, actor, meetup):
        with self.tx(write=True) as db:
            row, _ = self._visible(db, actor, meetup)
            if row["organizer"] != actor:
                raise RuleError("Only the organizer can cancel.")
            db.execute("UPDATE meetup SET state='cancelled' WHERE id=?", (meetup,))

    def rsvp(self, actor, meetup, response):
        with self.tx(write=True) as db:
            row, invite = self._visible(db, actor, meetup)
            if not invite or invite["response"] != "Accepted" or row["state"] != "confirmed" or response not in ("Going", "Maybe", "Can't go"):
                raise RuleError("Accept the invitation to RSVP for a confirmed meetup.")
            db.execute("UPDATE invitation SET rsvp=? WHERE meetup=? AND actor=?", (response, meetup, actor))

    def booking_terms(self, listing_id):
        """Reservation terms for a listing (data/listings.json ``booking``), or None if not bookable.

        Single source of truth for which listings are bookable and the cancellation text shown
        by the UI and the agent's book_listing tool.
        """
        booking = (self.listings.get(listing_id) or {}).get("booking")
        return dict(booking) if booking else None

    def is_bookable(self, listing_id):
        return self.booking_terms(listing_id) is not None

    def booking_total(self, listing_id, party):
        """Total price for a party, or None when the listing is not bookable or has no price."""
        terms = self.booking_terms(listing_id)
        price = terms.get("price_per_person") if terms else None
        return None if price is None else price * party

    def book(self, actor, meetup, party):
        with self.tx(write=True) as db:
            row, _ = self._visible(db, actor, meetup)
            terms = self.booking_terms(row["listing"])
            max_party = terms["max_party"] if terms else 8
            if row["organizer"] != actor or row["state"] != "confirmed" or not 1 <= party <= max_party:
                raise RuleError(f"Only the organizer can book for 1 to {max_party} people after confirmation.")
            if not terms:
                raise RuleError("This listing has no simulated reservation provider.")
            prior = db.execute("SELECT * FROM booking WHERE meetup=?", (meetup,)).fetchone()
            if prior:
                if prior["party"] != party:
                    raise RuleError("This meetup already has a reservation for a different party size.")
                return prior["id"]
            if datetime.fromisoformat(row["selected"]) <= self.clock():
                raise RuleError("The meeting time has already passed.")
            code = "DEMO-" + uuid4().hex[:8].upper()
            db.execute("INSERT INTO booking VALUES (?, ?, ?)", (code, meetup, party))
            return code

"""iCalendar (.ics) export for confirmed meetups. Times are written in UTC; apps display them locally."""
from datetime import datetime, timedelta, timezone

PRODID = "-//Event Finder demo//EN"


def _escape(text):
    return (str(text or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _fold(line):
    """Fold content lines longer than 75 octets (RFC 5545 section 3.1)."""
    data = line.encode("utf-8")
    if len(data) <= 75:
        return line
    parts, current = [], b""
    for char in line:
        encoded = char.encode("utf-8")
        if len(current) + len(encoded) > (75 if not parts else 74):
            parts.append(current.decode("utf-8"))
            current = b""
        current += encoded
    parts.append(current.decode("utf-8"))
    return "\r\n ".join(parts)


def _utc(value):
    moment = datetime.fromisoformat(value) if isinstance(value, str) else value
    if moment.tzinfo is None:
        raise ValueError("Calendar times must be timezone-aware.")
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def meetup_ics(meetup, listing, duration_minutes=90, now=None):
    """Return an .ics document for a confirmed (or cancelled after confirmation) meetup."""
    if not meetup.get("selected"):
        raise ValueError("Only meetups with a confirmed time can be exported.")
    start = datetime.fromisoformat(meetup["selected"])
    end = start + timedelta(minutes=duration_minutes)
    location = ", ".join(part for part in (listing.get("address"), listing.get("borough"), "New York, NY") if part)
    description = meetup.get("message") or ""
    if listing.get("starts"):
        description += f"\nEvent starts {listing['starts'].astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}."
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN", "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{meetup['id']}@event-finder.local",
        f"DTSTAMP:{_utc(now or datetime.now(timezone.utc))}",
        f"DTSTART:{_utc(start)}",
        f"DTEND:{_utc(end)}",
        f"SUMMARY:{_escape(meetup['title'])}",
        f"LOCATION:{_escape(location)}",
        f"DESCRIPTION:{_escape(description.strip())}",
        f"STATUS:{'CANCELLED' if meetup.get('state') == 'cancelled' else 'CONFIRMED'}",
    ]
    if listing.get("lat") is not None and listing.get("lon") is not None:
        lines.append(f"GEO:{listing['lat']:.6f};{listing['lon']:.6f}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"

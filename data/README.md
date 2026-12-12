# Seed data

All records in this folder (listings, reviews, people) are **synthetic demo data**. Names, bios,
reviews, ratings, prices, schedules and `source_url` links (example.org) are fictional. Real place
names are used only as neighbourhood landmarks; no listing reflects real opening hours, prices or reviews.

`event_finder/fixtures.py` imports these files (the "seed data -> import" source adapter).
Event `day_offset` is relative to the upcoming planning Saturday (next Saturday when today is a
Saturday); negative values are archived events anchored to today's New York date, so they are always past.

`people.json` entries may carry optional `discoverable`, `schedule_share` (default `true`) and `budget`
(default `null`). Seeded examples: `omar` is not discoverable, `tom` does not share his schedule, and
`priya` has a $20 budget.

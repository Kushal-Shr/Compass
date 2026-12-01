"""Capture real Google Calendar responses once, scrubbed, as a test fixture.

Run from the repo root, after `compass auth google`:
    .venv/bin/python scripts/capture_gcal_fixture.py

It fetches today plus 14 days from each calendar in config.yaml, keeps only the fields the
connector reads, and replaces event IDs, titles, calendar IDs and page tokens with fake ones.
Times, free/busy, event type, status and your own reply are kept, since the tests need them.
Attendee lists are cut to your own reply: no names or emails. Before saving it checks that every
string is a fake pattern, a Google vocabulary value or a date/time, and that there's no email
address, and refuses to save otherwise. It prints counts only.

Output: tests/fixtures/gcal/captured.json. Read it before committing it.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from compass.config import load_config, load_env
from compass.connectors.gcal import GCalError, GCalSource

OUT = Path("tests/fixtures/gcal/captured.json")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")
STATUSES = {"confirmed", "tentative", "cancelled"}
TRANSPARENCY = {"opaque", "transparent"}
EVENT_TYPES = {"default", "outOfOffice", "focusTime", "workingLocation", "birthday", "fromGmail"}
RESPONSES = {"needsAction", "declined", "tentative", "accepted"}
FAKE = {
    "id": re.compile(r"^evt\d+$"),
    "summary": re.compile(r"^Event \d+$"),
    "nextPageToken": re.compile(r"^page\d+$"),
}
ENUMS = {"status": STATUSES, "transparency": TRANSPARENCY, "eventType": EVENT_TYPES,
         "responseStatus": RESPONSES}


def _enum(value, allowed):
    return value if value is None or value in allowed else "other"


def _when(raw: dict) -> dict:
    out = {}
    if isinstance(raw.get("dateTime"), str) and DATETIME.match(raw["dateTime"]):
        out["dateTime"] = raw["dateTime"]
    if isinstance(raw.get("date"), str) and DATE.match(raw["date"]):
        out["date"] = raw["date"]
    return out


def _bad_strings(value, key: str = "") -> list[str]:
    if isinstance(value, dict):
        return [b for k, v in value.items() for b in _bad_strings(v, k)]
    if isinstance(value, list):
        return [b for v in value for b in _bad_strings(v, key)]
    if not isinstance(value, str):
        return []
    ok = ((key in FAKE and FAKE[key].match(value))
          or (key in ENUMS and value in ENUMS[key] | {"other"})
          or (key == "dateTime" and DATETIME.match(value))
          or (key == "date" and DATE.match(value)))
    return [] if ok else [key or "?"]


def main() -> int:
    config, secrets = load_config(), load_env()
    source = GCalSource(secrets.google_client_file, config.calendars, config.tz)
    start = datetime.combine(datetime.now(config.tz).date(), datetime.min.time(), tzinfo=config.tz)
    end = start + timedelta(days=15)

    event_ids: dict[str, str] = {}
    titles = 0
    fixture: dict = {"calendars": {}}
    try:
        for c, calendar_id in enumerate(source.calendar_ids(), start=1):
            pages = []
            for p, page in enumerate(source.iter_pages(calendar_id, start, end), start=1):
                items = []
                for raw in page.get("items", []):
                    fake_id = event_ids.setdefault(raw.get("id", ""), f"evt{len(event_ids) + 1:04d}")
                    titles += 1
                    item = {
                        "id": fake_id,
                        "summary": f"Event {titles}",
                        "status": _enum(raw.get("status"), STATUSES),
                        "start": _when(raw.get("start") or {}),
                        "end": _when(raw.get("end") or {}),
                    }
                    if "transparency" in raw:
                        item["transparency"] = _enum(raw["transparency"], TRANSPARENCY)
                    if "eventType" in raw:
                        item["eventType"] = _enum(raw["eventType"], EVENT_TYPES)
                    me = next((a for a in raw.get("attendees") or [] if a.get("self")), None)
                    if me:
                        item["attendees"] = [{"self": True, "responseStatus":
                                              _enum(me.get("responseStatus"), RESPONSES)}]
                    items.append(item)
                fake_page = {"items": items}
                if page.get("nextPageToken"):
                    fake_page["nextPageToken"] = f"page{p + 1}"
                pages.append(fake_page)
            fixture["calendars"][f"cal{c}"] = pages
    except GCalError as exc:
        print(f"Google Calendar capture failed: {exc}", file=sys.stderr)
        return 1

    text = json.dumps(fixture, indent=2, sort_keys=True)
    problems = [f"an unexpected value in '{k}'" for k in sorted(set(_bad_strings(json.loads(text))))]
    if EMAIL.search(text):
        problems.append("an email address")
    if problems:
        print(f"Refusing to save: found {', '.join(problems)}. Nothing was written.",
              file=sys.stderr)
        return 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text + "\n", encoding="utf-8")
    pages = sum(len(v) for v in fixture["calendars"].values())
    print(f"Saved {OUT}: {len(fixture['calendars'])} calendar(s), {titles} events, {pages} page(s). "
          "Read it before committing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

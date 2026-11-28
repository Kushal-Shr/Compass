"""Google Calendar: events on the configured calendars, as Events. Read-only scope.

Mapping:
- Declined (by you) and cancelled events are dropped, and so are "working location" markers.
- Free events (`transparency: transparent`) are kept with `busy=False`, so `freetime` never
  blocks time for them. Google often marks all-day events free by default.
- All-day events get `all_day=True`, with start/end at local midnights (end exclusive).
- Timed events are converted to `tz`.
- IDs are `gcal:<event id>`. An event shared onto two calendars appears once.

Sign-in: `token.json` is loaded and refreshed if it exists. Only `compass auth google` opens the
browser, so a scheduled run fails with a clear message instead of waiting on a login.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from ..models import Event
from .base import SourceResult

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]
PAGE_SIZE = 250
SKIPPED_TYPES = {"workingLocation"}
SIGN_IN_HELP = "Google sign-in needed. Run: compass auth google"


class GCalError(Exception):
    pass


class GCalStats(BaseModel):
    calendars: int = 0
    seen: int = 0
    kept: int = 0
    declined: int = 0
    cancelled: int = 0
    skipped_type: int = 0
    duplicates: int = 0
    free: int = 0       # kept, but busy=False
    all_day: int = 0    # kept


def _save_token(creds: Any, token_file: Path) -> None:
    token_file.write_text(creds.to_json(), encoding="utf-8")
    os.chmod(token_file, 0o600)


DESKTOP_CLIENT_HELP = (
    "The OAuth client in GOOGLE_CLIENT_FILE is a 'Web application' client, which only accepts "
    "fixed redirect addresses (Google shows 'redirect_uri_mismatch'). Create a 'Desktop app' "
    "client instead: Google Cloud console > APIs & Services > Credentials > Create credentials > "
    "OAuth client ID > Application type: Desktop app. Download its JSON into the Compass folder "
    "and point GOOGLE_CLIENT_FILE in .env at it.")


def _check_client_type(client_file: str) -> None:
    """Fail early, with the fix, if the client file isn't a Desktop ("installed") client.

    Reads only the top-level key, never prints the file.
    """
    import json
    try:
        kind = next(iter(json.loads(Path(client_file).read_text(encoding="utf-8"))), None)
    except (ValueError, OSError):
        raise GCalError("GOOGLE_CLIENT_FILE isn't a readable OAuth client JSON file.") from None
    if kind == "web":
        raise GCalError(DESKTOP_CLIENT_HELP)
    if kind != "installed":
        raise GCalError("GOOGLE_CLIENT_FILE doesn't look like an OAuth client file from Google "
                        "Cloud (expected a Desktop app client).")


def google_credentials(client_file: str | None, token_file: str | Path = "token.json",
                       interactive: bool = False, open_browser: bool = True) -> Any:
    """Load, refresh or (only when `interactive`) create read-only Google credentials.

    The sign-in always shows Google's account chooser, so a browser signed in to another
    account doesn't get picked silently. With `open_browser=False` the link is printed instead,
    to open in whichever browser profile or private window has the right account.
    """
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token_file = Path(token_file)
    creds = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
        if not set(SCOPES) <= set(creds.scopes or []):
            creds = None  # saved with other scopes: sign in again
    if creds and not creds.valid and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save_token(creds, token_file)
        except RefreshError:
            creds = None  # revoked, or expired (apps in Google's "Testing" mode expire in 7 days)
    if creds and creds.valid:
        return creds
    if not interactive:
        raise GCalError(SIGN_IN_HELP)
    if not client_file or not Path(client_file).exists():
        raise GCalError("GOOGLE_CLIENT_FILE in .env must point to the OAuth client JSON file.")
    _check_client_type(client_file)
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(client_file, SCOPES)
    creds = flow.run_local_server(
        port=0, open_browser=open_browser, prompt="select_account consent",
        authorization_prompt_message="Open this link and pick the account to connect:\n{url}\n")
    _save_token(creds, token_file)
    return creds


class GCalSource:
    name = "gcal"

    def __init__(self, client_file: str | None, calendars: list[str], tz: ZoneInfo,
                 token_file: str | Path = "token.json", service: Any = None):
        self._client_file = client_file
        self._calendars = list(calendars)
        self._tz = tz
        self._token_file = token_file
        self._service = service
        self.last_stats = GCalStats()

    def __repr__(self) -> str:
        return f"GCalSource(calendars={len(self._calendars)})"

    def _api(self) -> Any:
        if self._service is None:
            from googleapiclient.discovery import build
            creds = google_credentials(self._client_file, self._token_file, interactive=False)
            self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def iter_pages(self, calendar_id: str, start: datetime, end: datetime) -> Iterator[dict]:
        """Yield each raw `events.list` response page for one calendar."""
        token = None
        while True:
            try:
                page = self._api().events().list(
                    calendarId=calendar_id, timeMin=start.isoformat(), timeMax=end.isoformat(),
                    singleEvents=True, orderBy="startTime", maxResults=PAGE_SIZE,
                    pageToken=token,
                ).execute()
            except GCalError:
                raise
            except Exception as exc:  # googleapiclient.errors.HttpError and transport errors
                status = getattr(getattr(exc, "resp", None), "status", None)
                if status in (401, 403):
                    raise GCalError(f"Google refused access (HTTP {status}). {SIGN_IN_HELP}") from None
                if status == 404:
                    raise GCalError(f"Calendar not found: {calendar_id!r}. Check calendars in "
                                    "config.yaml.") from None
                raise GCalError(f"Google Calendar request failed ({type(exc).__name__}"
                                + (f", HTTP {status}" if status else "") + ")") from None
            yield page
            token = page.get("nextPageToken")
            if not token:
                return

    def _local(self, when: dict) -> tuple[datetime, bool]:
        if "dateTime" in when:
            return datetime.fromisoformat(when["dateTime"]).astimezone(self._tz), False
        return datetime.combine(date.fromisoformat(when["date"]), time(0), tzinfo=self._tz), True

    def _event(self, raw: dict, stats: GCalStats) -> Event | None:
        stats.seen += 1
        if raw.get("status") == "cancelled":
            stats.cancelled += 1
            return None
        if raw.get("eventType") in SKIPPED_TYPES:
            stats.skipped_type += 1
            return None
        me = next((a for a in raw.get("attendees") or [] if a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            stats.declined += 1
            return None
        start, all_day = self._local(raw["start"])
        end, _ = self._local(raw["end"])
        busy = raw.get("transparency") != "transparent"
        return Event(id=f"gcal:{raw['id']}", title=raw.get("summary") or "(busy)", start=start,
                     end=end, kind="fixed", all_day=all_day, busy=busy)

    def fetch(self, start: datetime, end: datetime) -> SourceResult:
        stats = GCalStats(calendars=len(self._calendars))
        events: dict[str, Event] = {}
        for calendar_id in self._calendars:
            for page in self.iter_pages(calendar_id, start, end):
                for raw in page.get("items", []):
                    event = self._event(raw, stats)
                    if event is None:
                        continue
                    if event.id in events:
                        stats.duplicates += 1
                        continue
                    events[event.id] = event
        stats.kept = len(events)
        stats.free = sum(not e.busy for e in events.values())
        stats.all_day = sum(e.all_day for e in events.values())
        self.last_stats = stats
        return SourceResult(source=self.name, events=list(events.values()))

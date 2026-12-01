"""Google Calendar connector against saved fixtures and a fake API client. No network."""

import importlib.util
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient import discovery

from compass.config import Config, Secrets
from compass.connectors.gcal import (REFRESH_HELP, SCOPES, SIGN_IN_HELP, GCalError, GCalSource,
                                     RefreshLogin, google_credentials)
from compass.engine.freetime import free_gaps, free_minutes

FIXTURES = Path(__file__).parent / "fixtures" / "gcal"
TZ = ZoneInfo("America/Chicago")
START = datetime(2026, 11, 28, tzinfo=TZ)
END = datetime(2026, 12, 13, tzinfo=TZ)

CONFIG = Config.model_validate({
    "timezone": "America/Chicago",
    "day_window": {"start": "08:00", "end": "23:00"},
    "protected": [],
    "planner": {"min_block_minutes": 25, "max_block_minutes": 90, "break_minutes": 10,
                "daily_cap_minutes": 360},
    "calendars": ["primary"],
    "models": {"writer": "claude-sonnet-5-5"},
})


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


class _Request:
    def __init__(self, result):
        self._result = result

    def execute(self):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class FakeService:
    """Mimics `service.events().list(...).execute()` over a fixture of pages per calendar."""

    def __init__(self, fixture: dict, error: Exception | None = None,
                 listed: list[list[dict]] | None = None):
        self.fixture, self.error = fixture, error
        self.calls: list[dict] = []
        self.lookups = 0
        # Pages of the calendar list. By default, each fixture calendar under its own ID.
        self.listed = listed or [[{"id": c} for c in fixture.get("calendars", {})]]

    def calendarList(self):
        service = self

        class CalendarList:
            def list(self, pageToken=None):
                service.lookups += 1
                if service.error:
                    return _Request(service.error)
                index = int(pageToken or 0)
                page = {"items": service.listed[index]}
                if index + 1 < len(service.listed):
                    page["nextPageToken"] = str(index + 1)
                return _Request(page)

        return CalendarList()

    def events(self):
        return self

    def list(self, **kw):
        self.calls.append(kw)
        if self.error:
            return _Request(self.error)
        pages = self.fixture["calendars"][kw["calendarId"]]
        index = 0 if kw.get("pageToken") is None else int(kw["pageToken"].removeprefix("page")) - 1
        return _Request(pages[index])


def fetch(fixture: dict, start=START, end=END):
    service = FakeService(fixture)
    source = GCalSource(None, list(fixture["calendars"]), TZ, service=service)
    return source.fetch(start, end), source.last_stats, service


def events(fixture=None, **kw):
    result, _, _ = fetch(fixture or load("synthetic.json"), **kw)
    return {e.id: e for e in result.events}


def test_declined_cancelled_and_working_location_skipped():
    got = events()
    assert "gcal:evt0002" not in got  # declined
    assert "gcal:evt0006" not in got  # cancelled
    assert "gcal:evt0007" not in got  # working location
    assert "gcal:evt0010" in got      # tentative reply is kept


def test_free_events_kept_but_never_block():
    got = events()
    free = got["gcal:evt0003"]
    assert free.busy is False and free.all_day is False
    monday = date(2026, 11, 30)
    with_free = free_minutes(monday, [free], CONFIG)
    assert with_free == free_minutes(monday, [], CONFIG)


def test_all_day_events_marked():
    got = events()
    one_day = got["gcal:evt0004"]
    assert one_day.all_day is True and one_day.busy is False
    assert (one_day.start, one_day.end) == (datetime(2026, 12, 1, tzinfo=TZ),
                                            datetime(2026, 12, 2, tzinfo=TZ))
    away = got["gcal:evt0005"]  # out of office, Dec 3-4, busy
    assert away.all_day is True and away.busy is True
    # A free all-day event doesn't block its day; a busy one blocks every day it covers.
    assert free_gaps(date(2026, 12, 1), [one_day], CONFIG) != []
    assert free_gaps(date(2026, 12, 3), [away], CONFIG) == []
    assert free_gaps(date(2026, 12, 4), [away], CONFIG) == []
    assert free_gaps(date(2026, 12, 5), [away], CONFIG) != []  # end date is exclusive


def test_times_converted_to_local():
    got = events()
    utc = got["gcal:evt0001"]           # 15:00Z
    assert utc.start.tzinfo == TZ
    assert (utc.start.time(), utc.start.utcoffset()) == (time(9, 0), timedelta(hours=-6))
    new_york = got["gcal:evt0008"]      # 10:00-05:00
    assert new_york.start.time() == time(9, 0) and new_york.end.time() == time(10, 30)
    late = got["gcal:evt0009"]          # 22:00 to 01:00 the next day
    assert late.end.date() == date(2026, 12, 3) and late.end.time() == time(1, 0)


def test_dst_offset():
    spring = events(end=datetime(2027, 4, 1, tzinfo=TZ))["gcal:evt0011"]  # 14:00Z in March
    assert (spring.start.time(), spring.start.utcoffset()) == (time(9, 0), timedelta(hours=-5))


def test_ids_kind_and_titles():
    got = events()
    assert all(e.id.startswith("gcal:") and e.kind == "fixed" for e in got.values())
    assert got["gcal:evt0001"].title == "Event 1"


def test_pagination_and_request_params():
    result, stats, service = fetch(load("synthetic.json"))
    assert "gcal:evt0005" in {e.id for e in result.events}  # from page 2
    assert [c.get("pageToken") for c in service.calls if c["calendarId"] == "cal1"] == [None, "page2"]
    first = service.calls[0]
    assert first["singleEvents"] is True and first["orderBy"] == "startTime"
    assert first["timeMin"] == START.isoformat() and first["timeMax"] == END.isoformat()


def test_shared_event_appears_once_and_stats():
    result, stats, _ = fetch(load("synthetic.json"))
    assert [e.id for e in result.events].count("gcal:evt0001") == 1
    assert stats.model_dump() == {"calendars": 2, "seen": 12, "kept": 8, "declined": 1,
                                  "cancelled": 1, "skipped_type": 1, "duplicates": 1,
                                  "free": 2, "all_day": 2}


def test_auth_errors_are_clear():
    class Denied(Exception):
        class resp:
            status = 401

    source = GCalSource(None, ["cal1"], TZ, service=FakeService({}, error=Denied()))
    with pytest.raises(GCalError, match="HTTP 401"):
        source.fetch(START, END)

    class Missing(Exception):
        class resp:
            status = 404

    source = GCalSource(None, ["nope@example.com"], TZ,
                        service=FakeService({}, error=Missing()))
    with pytest.raises(GCalError, match="Calendar not found"):
        source.fetch(START, END)


def test_no_token_never_opens_a_browser(tmp_path):
    with pytest.raises(GCalError) as err:
        google_credentials("client_secret_x.json", tmp_path / "token.json", interactive=False)
    assert str(err.value) == SIGN_IN_HELP


def test_interactive_needs_client_file(tmp_path):
    with pytest.raises(GCalError, match="GOOGLE_CLIENT_FILE"):
        google_credentials(str(tmp_path / "missing.json"), tmp_path / "token.json",
                           interactive=True)


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("*.json")))
def test_every_fixture_maps_cleanly(name):
    fixture = load(name)
    result, stats, _ = fetch(fixture, datetime(2000, 1, 1, tzinfo=TZ),
                             datetime(2100, 1, 1, tzinfo=TZ))
    assert stats.kept == len(result.events)
    for e in result.events:
        assert e.start.tzinfo == TZ and e.start <= e.end
    assert "@" not in json.dumps(fixture)


def test_web_client_file_gives_desktop_help(tmp_path):
    web = tmp_path / "client_secret_web.json"
    web.write_text(json.dumps({"web": {"client_id": "x"}}))
    with pytest.raises(GCalError, match="Desktop app"):
        google_credentials(str(web), tmp_path / "token.json", interactive=True)
    junk = tmp_path / "client_secret_junk.json"
    junk.write_text("not json")
    with pytest.raises(GCalError, match="readable"):
        google_credentials(str(junk), tmp_path / "token.json", interactive=True)


# --- calendars by name -----------------------------------------------------------------------

LISTED = [
    [{"id": "me@example.com", "summary": "Me", "primary": True},
     {"id": "abc@import.example.com", "summary": "Calendar"},
     {"id": "def@import.example.com", "summary": "Someone's Calendar Feed"}],
    [{"id": "ghi@group.example.com", "summary": "feed-123", "summaryOverride": "Work Shifts"}],
]


def named(*calendars: str, listed=LISTED):
    ids = ["primary", "abc@import.example.com", "ghi@group.example.com"]
    service = FakeService({"calendars": {i: [{"items": []}] for i in ids}}, listed=listed)
    return GCalSource(None, list(calendars), TZ, service=service), service


def test_calendars_are_found_by_name_across_list_pages():
    source, service = named("primary", "calendar", "Work Shifts")
    source.fetch(START, END)
    source.fetch(START, END)
    asked = [call["calendarId"] for call in service.calls]
    assert asked == ["primary", "abc@import.example.com", "ghi@group.example.com"] * 2
    assert service.lookups == 2  # both pages, once


def test_ids_need_no_lookup():
    source, service = named("primary", "abc@import.example.com")
    source.fetch(START, END)
    assert service.lookups == 0


@pytest.mark.parametrize("name", ["Nope", "feed-123", "Work"])
def test_an_unknown_name_fails_the_source(name):
    # "feed-123" was renamed to "Work Shifts", and part of a name doesn't count.
    source, service = named("primary", name)
    with pytest.raises(GCalError, match=f"Calendar not found: '{name}'"):
        source.fetch(START, END)
    assert service.calls == []


def test_a_name_used_twice_fails():
    source, _ = named("Calendar", listed=[[{"id": "a@x", "summary": "Calendar"},
                                           {"id": "b@x", "summary": "calendar"}]])
    with pytest.raises(GCalError, match="2 calendars are named 'Calendar'"):
        source.fetch(START, END)


def test_a_refused_calendar_list_is_explained():
    class Denied(Exception):
        resp = type("R", (), {"status": 403})()

    source = GCalSource(None, ["Calendar"], TZ,
                        service=FakeService({"calendars": {}}, error=Denied()))
    with pytest.raises(GCalError, match="HTTP 403"):
        source.fetch(START, END)


# --- refresh token (GitHub Actions) ----------------------------------------------------------

SECRETS = Secrets(google_client_id="fake-client-id",
                  google_client_secret="fakefakefakefake",
                  google_refresh_token="dummydummydummy")


@pytest.fixture
def no_browser(monkeypatch):
    monkeypatch.setattr(InstalledAppFlow, "from_client_secrets_file",
                        lambda *a, **k: pytest.fail("a browser sign-in was started"))


@pytest.fixture
def built_with(monkeypatch):
    """Replaces the Google API client with a fake and records the credentials it was given."""
    used = []

    def build(*args, credentials, **kwargs):
        used.append(credentials)
        return FakeService({"calendars": {"cal1": [{"items": []}]}})

    monkeypatch.setattr(discovery, "build", build)
    return used


def saved_token(tmp_path) -> Path:
    path = tmp_path / "token.json"
    path.write_text(json.dumps({
        "token": "madeupaccess", "refresh_token": "madeuprefresh", "client_id": "file-client-id",
        "client_secret": "madeupmadeup", "scopes": SCOPES, "expiry": "2999-01-01T00:00:00Z"}))
    return path


@pytest.mark.parametrize("with_token_file", [False, True])
def test_the_three_values_sign_in_without_a_browser(tmp_path, monkeypatch, no_browser,
                                                    built_with, with_token_file):
    token = saved_token(tmp_path) if with_token_file else tmp_path / "token.json"
    before = token.read_text() if with_token_file else None

    def refresh(self, request):
        self.token = "freshaccess"

    monkeypatch.setattr(Credentials, "refresh", refresh)
    GCalSource(None, ["cal1"], TZ, token_file=token,
               login=RefreshLogin.from_secrets(SECRETS)).fetch(START, END)
    (creds,) = built_with
    assert (creds.client_id, creds.client_secret, creds.refresh_token, creds.token) == (
        "fake-client-id", "fakefakefakefake", "dummydummydummy", "freshaccess")
    assert list(creds.scopes) == SCOPES
    assert (token.read_text() if token.exists() else None) == before  # no file read or written


@pytest.mark.parametrize("secrets", [
    Secrets(),
    SECRETS.model_copy(update={"google_client_id": None}),
    SECRETS.model_copy(update={"google_client_secret": None}),
    SECRETS.model_copy(update={"google_refresh_token": None}),
])
def test_without_all_three_the_saved_token_is_used(tmp_path, no_browser, built_with, secrets):
    login = RefreshLogin.from_secrets(secrets)
    assert login is None
    GCalSource(None, ["cal1"], TZ, token_file=saved_token(tmp_path), login=login).fetch(START, END)
    assert built_with[0].refresh_token == "madeuprefresh"


def test_a_rejected_refresh_token_is_explained_without_secrets(monkeypatch, no_browser):
    def refresh(self, request):
        raise RefreshError("invalid_grant: dummydummydummy")

    monkeypatch.setattr(Credentials, "refresh", refresh)
    source = GCalSource(None, ["cal1"], TZ, login=RefreshLogin.from_secrets(SECRETS))
    with pytest.raises(GCalError) as err:
        source.fetch(START, END)
    assert str(err.value) == REFRESH_HELP and "dummy" not in str(err.value)


def test_a_login_never_shows_its_secrets():
    shown = repr(RefreshLogin.from_secrets(SECRETS))
    assert "fakefakefakefake" not in shown and "dummydummydummy" not in shown


def test_fresh_signs_in_again_even_with_a_good_token(tmp_path, monkeypatch):
    client = tmp_path / "client_secret_desktop.json"
    client.write_text(json.dumps({"installed": {"client_id": "x"}}))
    token = saved_token(tmp_path)
    new = Credentials(token="newaccess", refresh_token="newrefresh")

    class Flow:
        def run_local_server(self, **kwargs):
            return new

    monkeypatch.setattr(InstalledAppFlow, "from_client_secrets_file", lambda *a, **k: Flow())
    assert google_credentials(str(client), token, interactive=True, fresh=True) is new
    assert "newrefresh" in token.read_text()


# --- scripts/google_auth.py ------------------------------------------------------------------

@pytest.fixture
def auth_script(monkeypatch):
    path = Path(__file__).resolve().parent.parent / "scripts" / "google_auth.py"
    spec = importlib.util.spec_from_file_location("google_auth_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "load_env", lambda: Secrets(google_client_file="client.json"))
    return module


def test_the_script_wont_print_secrets_into_a_file_or_pipe(auth_script, monkeypatch, capsys):
    monkeypatch.setattr(auth_script, "google_credentials",
                        lambda *a, **k: pytest.fail("signed in anyway"))
    assert auth_script.main([]) == 1
    out, err = capsys.readouterr()
    assert out == "" and "terminal" in err


def test_the_script_prints_the_three_values_with_a_warning(auth_script, monkeypatch, capsys):
    asked = {}

    def sign_in(client_file, **kwargs):
        asked.update(kwargs, client_file=client_file)
        return Credentials(token="a", refresh_token="dummydummydummy",
                           client_id="fake-client-id", client_secret="fakefakefakefake")

    monkeypatch.setattr(auth_script, "google_credentials", sign_in)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert auth_script.main(["--no-browser"]) == 0
    out = capsys.readouterr().out
    assert asked == {"client_file": "client.json", "interactive": True, "open_browser": False,
                     "fresh": True}
    assert out.index("SECRET") < out.index("fake-client-id")
    for line in ("GOOGLE_CLIENT_ID\nfake-client-id", "GOOGLE_CLIENT_SECRET\nfakefakefakefake",
                 "GOOGLE_REFRESH_TOKEN\ndummydummydummy"):
        assert line in out

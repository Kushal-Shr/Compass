"""Google Calendar connector against saved fixtures and a fake API client. No network."""

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from compass.config import Config
from compass.connectors.gcal import SIGN_IN_HELP, GCalError, GCalSource, google_credentials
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

    def __init__(self, fixture: dict, error: Exception | None = None):
        self.fixture, self.error = fixture, error
        self.calls: list[dict] = []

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

    source = GCalSource(None, ["nope"], TZ, service=FakeService({}, error=Missing()))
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

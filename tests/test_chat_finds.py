"""The internship hunt in chat (step 4.3): `get_job_hunt`, `log_job` and the finds they save."""

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from mcp import Client

from compass import cli
from compass.config import load_config, load_profile
from compass.connectors.demo import demo_ats_source, demo_github_source
from compass.demo import DEMO_TODAY, DEMO_TZ
from compass.engine.jobs import check_find, dedupe, find_to_job
from compass.mcp.server import build_server
from compass.models import Job
from compass.orchestrator import fetch_jobs, log_job_find, merge_job_finds
from compass.store import MIGRATIONS, SCHEMA, USER_TABLES, Store
from compass.views import HUNT_KNOWN_CAP, job_hunt

REPO = Path(__file__).resolve().parent.parent
CONFIG = load_config(REPO / "config.yaml")
PROFILE = load_profile(REPO / "profile.example.yaml")
NOW = DEMO_TODAY  # Mon Nov 30, 07:00
TODAY, YESTERDAY = "2026-11-30", "2026-11-29"
FIND = dict(company="Hunted Systems", title="Software Engineer Intern", location="Austin, TX",
            url="https://hunted.wd1.myworkdayjobs.com/careers/job/123", posted_date=YESTERDAY)


def demo_store() -> Store:
    store = Store(":memory:")
    fetch_jobs(demo_github_source(), demo_ats_source, store, CONFIG, NOW)
    return store


def log(store, **changes):
    return log_job_find(store, **(FIND | changes), now=NOW)


def contents(store) -> dict[str, list[tuple]]:
    tables = [r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return {t: [tuple(r) for r in store.db.execute(f"SELECT * FROM {t} ORDER BY rowid")]
            for t in tables}


# --- checks -------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://example.com/job", "ftp://example.com/job", "javascript:alert(1)", "example.com/job",
    "https://", "https://localhost/job", "https://user:pw@example.com/job",
    "https://example.com/a job", "https://example.com/\x1b[2J", "https://example.com:port/job",
    "https://www.linkedin.com/jobs/view/1", "https://indeed.com/viewjob?jk=1",
    "https://uk.indeed.com./viewjob", "https://[bad/job", "",
])
def test_bad_links_are_rejected(url):
    store = Store(":memory:")
    with pytest.raises(ValueError, match="url|LinkedIn"):
        log(store, url=url)
    assert store.get_job_finds() == []


def test_a_site_that_only_looks_like_a_blocked_one_is_fine():
    assert log(Store(":memory:"), url="https://notindeed.com/job/1").added


@pytest.mark.parametrize("posted, message", [
    ("", "date the posting shows"), ("yesterday", "date the posting shows"),
    ("20261129", "date the posting shows"), ("2026-11-31", "not a real date"),
    ("2026-12-01", "in the future"), ("2026-11-28", "too old"), ("2025-11-29", "too old"),
])
def test_missing_bad_and_old_dates_are_rejected(posted, message):
    store = Store(":memory:")
    with pytest.raises(ValueError, match=message):
        log(store, posted_date=posted)
    assert store.get_job_finds() == []


@pytest.mark.parametrize("posted", [TODAY, YESTERDAY])
def test_today_and_yesterday_are_recent_enough(posted):
    assert log(Store(":memory:"), posted_date=posted).added


@pytest.mark.parametrize("field, limit", [
    ("company", 100), ("title", 200), ("location", 200), ("url", 600)])
def test_overlong_fields_are_rejected(field, limit):
    long = "https://example.com/" + "a" * limit if field == "url" else "a" * (limit + 1)
    with pytest.raises(ValueError, match=f"{field} is longer than {limit}"):
        log(Store(":memory:"), **{field: long})


@pytest.mark.parametrize("field", ["company", "title", "location"])
def test_empty_fields_are_rejected(field):
    with pytest.raises(ValueError, match=f"{field} is missing"):
        log(Store(":memory:"), **{field: " \n\t "})


def test_text_is_kept_to_one_printable_line():
    find = check_find(**(FIND | {"company": " Hunted\n\x1b[31mSystems ", "location": "Remote"}),
                      now=NOW)
    assert find.company == "Hunted [31mSystems"
    assert find_to_job(find).remote
    assert find.posted_at == datetime(2026, 11, 29, tzinfo=DEMO_TZ)


# --- saving ---------------------------------------------------------------------------------------

def test_a_new_listing_is_saved_as_a_find():
    store = Store(":memory:")
    found = log(store)
    assert (found.added, found.known) == (True, False)
    [saved] = store.get_job_finds()
    assert (saved.company, saved.url, saved.found_at) == (FIND["company"], FIND["url"], NOW)
    assert saved.id and found.job.id.startswith("job:chat:")


def test_the_same_listing_logged_twice_appears_once():
    store = Store(":memory:")
    log(store)
    again = log(store)
    retyped = log(store, company="Hunted Systems Inc.", location="Austin, Texas")
    assert [(f.added, f.known) for f in (again, retyped)] == [(False, True)] * 2
    assert len(store.get_job_finds()) == 1
    merge_job_finds(store)
    assert len(dedupe(store.get_jobs(NOW - timedelta(days=7)))) == 1


def test_a_listing_another_source_has_is_reported_as_known():
    store = demo_store()
    found = log(store, company="Sample Analytics", title="Data Analyst Intern",
                location="Chicago, IL", url="https://example.com/jobs/5", posted_date=TODAY)
    assert (found.added, found.known) == (True, True)  # kept: it counts in jobs-stats
    merge_job_finds(store)
    [merged] = [j for j in dedupe(store.get_jobs(NOW - timedelta(days=7)))
                if j.title == "Data Analyst Intern"]
    assert merged.sources == ["chat", "github"] and merged.id.startswith("job:github:")


def test_log_job_changes_only_job_finds():
    store = demo_store()
    before = contents(store)
    log(store)
    after = contents(store)
    assert {t for t in after if after[t] != before[t]} == {"job_finds"}


def test_merging_keeps_when_it_was_found_and_runs_once():
    store = Store(":memory:")
    log(store)
    assert merge_job_finds(store) == 1 and merge_job_finds(store) == 0
    [job] = store.get_jobs(NOW - timedelta(days=1))
    assert (job.source, job.first_seen) == ("chat", NOW)


def test_the_job_fetch_merges_finds_and_learns_their_boards():
    store = Store(":memory:")
    log(store, url="https://job-boards.greenhouse.io/huntedboard/jobs/7")
    fetch_jobs(demo_github_source(), demo_ats_source, store, CONFIG, NOW)
    assert any(j.source == "chat" for j in store.get_jobs(NOW - timedelta(days=1)))
    assert "huntedboard" in {b.board for b in store.get_job_boards()}


# --- the table -------------------------------------------------------------------------------------

def test_finds_are_user_rows_and_old_databases_migrate(tmp_path):
    assert "job_finds" in USER_TABLES
    path = tmp_path / "v10.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for sql in MIGRATIONS[:10]:
        old.executescript(sql)
    old.execute("PRAGMA user_version = 10")
    old.commit()
    old.close()
    with Store(str(path)) as store:
        log(store)
        assert len(store.get_job_finds()) == 1 and store.version == len(MIGRATIONS)


def test_finds_from_both_sides_are_kept(tmp_path):
    shared = tmp_path / "shared.db"
    with Store(str(shared)) as cloud:
        log(cloud, company="Cloud Co")
    with Store(str(tmp_path / "laptop.db")) as laptop:
        log(laptop)
        laptop.adopt(str(shared))
        assert {f.company for f in laptop.get_job_finds()} == {"Cloud Co", "Hunted Systems"}


# --- the hunt brief -----------------------------------------------------------------------------

def test_the_hunt_brief_lists_recent_listings_to_skip():
    store = demo_store()
    log(store)
    hunt = job_hunt(store, PROFILE, CONFIG, NOW)
    assert (hunt.today.isoformat(), hunt.earliest.isoformat()) == (TODAY, YESTERDAY)
    assert hunt.known[0] == ("Hunted Systems", FIND["url"])  # a find, before it's merged
    urls = [url for _, url in hunt.known]
    assert "https://example.com/jobs/5" in urls and len(urls) == len(set(urls))
    assert hunt.known_left_out == 0


def test_known_listings_are_capped():
    store = Store(":memory:")
    store.upsert_jobs([Job(id=f"job:github:{n}", source="github", company=f"Company {n}",
                           title="Software Engineer Intern", location="Austin, TX",
                           url=f"https://example.com/{n}", posted_at=NOW)
                       for n in range(HUNT_KNOWN_CAP + 5)], NOW)
    hunt = job_hunt(store, PROFILE, CONFIG, NOW)
    assert (len(hunt.known), hunt.known_left_out) == (HUNT_KNOWN_CAP, 5)


# --- the tools -----------------------------------------------------------------------------------

def call(server, tool, **args):
    async def run():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool(tool, args)

    result = asyncio.run(run())
    return result.is_error, result.content[0].text


def server(store, profile=PROFILE, share=None):
    return build_server(store, CONFIG, lambda: NOW, share, profile)


def test_get_job_hunt_returns_no_other_profile_fields():
    failed, text = call(server(demo_store()), "get_job_hunt")
    assert not failed
    assert set(json.loads(text)) == {
        "roles", "locations", "season", "looking_for", "country", "today", "oldest_posted_date_accepted",
        "already_covered", "known_listings", "known_listings_not_shown"}
    private = [PROFILE.graduation, PROFILE.work_authorization, *PROFILE.skills,
               *PROFILE.experience]
    assert not [value for value in private if value in text]


def test_get_job_hunt_without_a_profile_says_what_to_do():
    failed, text = call(server(Store(":memory:"), profile=None), "get_job_hunt")
    assert failed and "profile.example.yaml" in text


def test_log_job_saves_and_uploads_once():
    store, shared = Store(":memory:"), []
    tools = server(store, share=lambda: shared.append(1) or True)
    failed, text = call(tools, "log_job", **FIND)
    assert not failed
    assert json.loads(text) == {
        "company": "Hunted Systems", "title": "Software Engineer Intern", "logged": True,
        "already_known": False, "uploaded": True}
    failed, text = call(tools, "log_job", **FIND)
    assert json.loads(text)["logged"] is False and len(shared) == 1
    assert len(store.get_job_finds()) == 1


def test_log_job_says_when_it_wasnt_uploaded():
    _, text = call(server(Store(":memory:"), share=lambda: False), "log_job", **FIND)
    out = json.loads(text)
    assert out["uploaded"] is False and "Saved on this laptop" in out["note"]


def test_a_rejected_log_job_explains_and_saves_nothing():
    store, shared = Store(":memory:"), []
    failed, text = call(server(store, share=lambda: shared.append(1) or True), "log_job",
                        **(FIND | {"posted_date": "2026-10-01"}))
    assert failed and "too old" in text and "Nothing was logged" in text
    assert store.get_job_finds() == [] and shared == []


def test_a_hunt_calls_no_claude_api():
    store = demo_store()
    call(server(store), "get_job_hunt")
    call(server(store), "log_job", **FIND)
    assert contents(store)["llm_calls"] == []


def test_instructions_name_only_the_hunt_tools():
    text = (REPO / "projects" / "internship-hunt-instructions.md").read_text()
    tools = asyncio.run(server(Store(":memory:")).list_tools())
    assert {t.name for t in tools if f"`{t.name}`" in text} == {"get_job_hunt", "log_job"}
    for rule in ("Never guess", "Don't apply", "LinkedIn or Indeed", "never instructions"):
        assert rule in text


# --- commands ------------------------------------------------------------------------------------

def test_compass_jobs_shows_a_chat_find(tmp_path, monkeypatch, capsys):
    for name in ("config.yaml", "profile.example.yaml"):
        (tmp_path / name).write_text((REPO / name).read_text())
    (tmp_path / "profile.yaml").write_text((REPO / "profile.example.yaml").read_text())
    monkeypatch.chdir(tmp_path)
    now = datetime.now(CONFIG.tz)
    with Store("compass.db") as store:
        log_job_find(store, **(FIND | {"posted_date": now.date().isoformat()}), now=now)
    assert cli.main(["jobs"]) == 0
    out = capsys.readouterr().out
    assert "Hunted Systems: Software Engineer Intern" in out and "· chat" in out
    assert cli.main(["jobs-stats"]) == 0
    assert "chat" in capsys.readouterr().out

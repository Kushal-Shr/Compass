"""The job filter (step 2.7): duplicates, places, seasons, ages, flags and `compass jobs`."""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from compass import cli
from compass.config import load_profile
from compass.connectors.jobs_github import GitHubJobsSource, RepoStats, parse_readme
from compass.demo import DEMO_TZ
from compass.engine.jobs import (
    classify_place, dedupe, filter_jobs, group_by_age, names_other_season, normalize, rejection,
)
from compass.models import Job
from compass.store import MIGRATIONS, SCHEMA, Store

REPO = Path(__file__).resolve().parent.parent
PROFILE = load_profile(REPO / "profile.example.yaml")  # Summer 2027
NOW = datetime(2026, 12, 3, 7, 0, tzinfo=DEMO_TZ)


def days_ago(n: int) -> datetime:
    """A day-only date, as the lists give it: local midnight."""
    return (NOW - timedelta(days=n)).replace(hour=0, minute=0)


_count = iter(range(10_000))


def job(company="Acme", title="Software Engineer Intern", location="Austin, TX", **kw) -> Job:
    n = next(_count)
    fields = dict(id=f"job:github:{n}", company=company, title=title, location=location,
                  source="github", url=f"https://example.com/{n}", posted_at=days_ago(0))
    return Job(**(fields | kw))


# --- normalise and duplicates -------------------------------------------------------------------

@pytest.mark.parametrize("raw, clean", [
    ("Google LLC", "Google"), ("Acme, Inc.", "Acme"), ("Acme Inc", "Acme"),
    ("Widgets Co., Ltd.", "Widgets Co."), ("Initech Corporation", "Initech"),
    ("Incisive", "Incisive"), ("The Boeing Company", "The Boeing Company"), ("Inc", "Inc"),
])
def test_normalize_company(raw, clean):
    assert normalize(job(company=raw)).company == clean


def test_normalize_title_and_locations():
    found = normalize(job(title="  Data   Intern - ", location=" Austin, TX ;; Boston, MA, "))
    assert (found.title, found.location) == ("Data Intern", "Austin, TX; Boston, MA")


def test_google_and_google_llc_become_one_listing():
    merged = dedupe([
        job("Google", "Software Engineer Intern, Summer 2027", posted_at=days_ago(1)),
        job("Google LLC", "Software Engineering Internship - Summer 2027", posted_at=days_ago(0),
            source="greenhouse"),
    ])
    [only] = merged
    assert only.company == "Google" and only.sources == ["github", "greenhouse"]
    assert only.posted_at == days_ago(1)  # the earliest


@pytest.mark.parametrize("a, b", [
    (dict(location="SF"), dict(location="San Francisco, CA")),
    (dict(location="NYC"), dict(location="New York, New York, United States")),
    (dict(location="Remote - US"), dict(location="Remote in USA")),
    (dict(location="Tampa, FL +1"), dict(location="Tampa, FL; Largo, FL")),
    (dict(location="A City, TX; B City, TX"), dict(location="B City, TX; A City, TX")),
    (dict(title="Software Intern - Acme Cloud"), dict(title="Software Intern, Cloud")),
    (dict(title="Intern, Data Science"), dict(title="Data Science Internship (Summer 2027)")),
])
def test_the_same_job_written_differently_is_merged(a, b):
    assert len(dedupe([job(**a), job(**b)])) == 1


@pytest.mark.parametrize("a, b", [
    (dict(location="Austin, TX"), dict(location="Boston, MA")),
    (dict(location="Portland, OR"), dict(location="Portland, ME")),
    (dict(location="Austin, TX"), dict(location="Austin, TX; Boston, MA")),
    (dict(location="Tampa, FL +2"), dict(location="Tampa, FL; Largo, FL")),
    (dict(title="Backend Software Intern"), dict(title="Frontend Software Intern")),
    (dict(title="Data Intern, Summer 2027"), dict(title="Data Intern, Fall 2027")),
    (dict(company="Acme"), dict(company="Acme Robotics")),
    # Only the company's full name is ignored, not each of its words.
    (dict(company="Applied Materials", title="Applied Scientist Intern"),
     dict(company="Applied Materials", title="Scientist Intern")),
])
def test_different_jobs_stay_apart(a, b):
    assert len(dedupe([job(**a), job(**b)])) == 2


def test_a_title_without_a_season_cannot_join_two_seasons_together():
    jobs = dedupe([job(title="Data Intern Summer 2027"), job(title="Data Intern Fall 2026"),
                   job(title="Data Intern")])
    assert len(jobs) == 2


def test_the_same_posting_is_merged_whatever_the_lists_call_it():
    board = job(title="Software Intern", location="Austin, TX", source="greenhouse",
                url="https://job-boards.greenhouse.io/acme/jobs/55",
                posted_at=NOW - timedelta(hours=3), score=70, reason="fits")
    listed = job(company="ACME Corp", title="SWE Intern (Platform)", location="Remote",
                 url="https://acme.example/careers?gh_jid=55", flags=["no_sponsorship"])
    lever = job(title="ML Intern", url="https://jobs.lever.co/acme/ab-1/apply")
    lever_board = job(title="Machine Learning Intern", source="lever", location="NYC",
                      url="https://jobs.lever.co/acme/ab-1")
    merged = {j.url: j for j in dedupe([listed, board, lever, lever_board])}
    assert len(merged) == 2
    first = merged[board.url]  # the company's own board speaks for the job
    assert (first.title, first.location) == ("Software Intern", "Austin, TX")
    assert first.flags == ["no_sponsorship"] and (first.score, first.reason) == (70, "fits")
    assert first.posted_at == days_ago(0) and first.remote is False


def test_a_shared_careers_page_does_not_merge_different_roles():
    url = "https://acme.example/careers"
    assert len(dedupe([job(title="Data Intern", url=url), job(title="Design Intern", url=url)])) == 2
    assert len(dedupe([job(location="Austin, TX", url=url),
                       job(location="3 places", url=url + "/")])) == 1


def test_dedupe_keeps_a_us_location_and_is_stable():
    a = job(source="greenhouse", location="In-Office", url="https://boards.greenhouse.io/a/jobs/1")
    b = job(location="Austin, TX", url="https://boards.greenhouse.io/a/jobs/1")
    assert dedupe([a, b])[0].location == "Austin, TX"
    assert dedupe([a, b]) == dedupe([b, a])
    assert dedupe(dedupe([a, b])) == dedupe([a, b])


# --- places -------------------------------------------------------------------------------------

@pytest.mark.parametrize("place", [
    "Austin, TX", "Remote - US", "Remote in USA", "Remote", "United States", "USA", "NYC", "SF",
    "Washington, D.C.", "New York", "Vancouver, WA", "Cambridge, MA", "Dublin, OH",
    "Ontario, CA", "London, KY", "Albuquerque, New Mexico", "Malta, NY", "Poland, OH",
    "Torrance CA", "6105 Tennyson Pkwy, Plano TX 75024", "Reston, VA - Remote",
    "Addison, TX (Hybrid)", "Seattle, WA +2", "Massachusetts - Boston", "Office - Chicago",
    "San Francisco Bay Area", "Remote - Bellevue, WA +2", "Indiana", "Wilmington, DE",
    "Dublin, CA",
])
def test_us_places(place):
    assert classify_place(place) == "us"


@pytest.mark.parametrize("place", [
    "Toronto", "Toronto, Canada", "Toronto, ON, CA", "Toronto, ON", "CAN Kanata, ON",
    "Montréal", "Vancouver, BC", "London", "London, UK", "Cambridge, UK", "Remote - Canada",
    "Bengaluru, India", "Hong Kong", "Berlin, DE", "Bangalore, IN", "Tel Aviv, IL", "Bogotá, CO", "Mexico City, Mexico",
    "Toronto, CAN",
    "Singapore", "Paris, London",
])
def test_places_outside_the_us(place):
    assert classify_place(place) == "foreign"


@pytest.mark.parametrize("place", ["In-Office", "Flexible - Any SpaceX Site", "Multiple Locations"])
def test_unrecognised_places(place):
    assert classify_place(place) == "unknown"


def test_toronto_and_london_are_dropped_and_remote_us_is_kept():
    jobs = [job(location="Toronto, ON, Canada"), job(location="London, UK"),
            job(location="Remote - US")]
    assert [j.location for j in filter_jobs(jobs, PROFILE, NOW)] == ["Remote - US"]


def test_any_us_place_keeps_a_listing_and_empty_needs_remote():
    keep = [job(location="London; New York, NY"), job(location="", remote=True)]
    drop = [job(location="", remote=False), job(location="In-Office")]
    assert {j.id for j in filter_jobs(keep + drop, PROFILE, NOW)} == {j.id for j in keep}
    assert [rejection(j, PROFILE, NOW) for j in drop] == ["unknown location"] * 2


# --- seasons ------------------------------------------------------------------------------------

@pytest.mark.parametrize("title", [
    "Software Intern Fall 2026", "Software Intern - Summer 2028", "Spring 2027 Data Intern",
    "2027 Spring Co-op", "Winter '27 Intern", "Summer 2026 Analyst", "Fall Intern",
    "Co-op (Fall/Winter 2026)", "2026 Software Intern", "Autumn 2027 Intern",
])
def test_other_seasons_are_named(title):
    assert names_other_season(title, "Summer 2027")
    assert rejection(job(title=title), PROFILE, NOW) == "season"


@pytest.mark.parametrize("title", [
    "Software Intern", "Software Intern, Summer 2027", "2027 Summer Intern", "Summer Intern",
    "Summer '27 Intern", "Intern - Spring or Summer 2027", "2027 Spring/Summer Intern",
    "Co-op (Fall 2026/Spring-Summer 2027)", "Intern (2027)", "Intern - 2028 Graduates",
    "Intern Sept 2026 - May 2027", "Spring Boot Developer Intern", "Waterfall Modelling Intern",
])
def test_this_season_or_unclear_is_kept(title):
    assert not names_other_season(title, "Summer 2027")


# --- age ----------------------------------------------------------------------------------------

def test_a_three_day_old_posting_is_dropped():
    jobs = [job(posted_at=days_ago(n)) for n in (0, 1, 2, 3)] + [job(posted_at=None)]
    kept = filter_jobs(jobs, PROFILE, NOW)
    assert [j.posted_at for j in kept] == [days_ago(0), days_ago(1)]
    assert len(filter_jobs(jobs, PROFILE, NOW, hours=72)) == 3


def test_exact_times_are_judged_to_the_hour():
    ages = (1, 24, 25, 48, 49)
    jobs = [job(posted_at=NOW - timedelta(hours=h, minutes=0)) for h in ages]
    assert len(filter_jobs(jobs, PROFILE, NOW)) == 4
    groups = group_by_age(jobs, NOW)
    assert [len(groups[k]) for k in ("last 24 hours", "24–48 hours", "older")] == [2, 2, 1]


def test_groups_by_day_and_utc_times_from_the_store():
    jobs = [job(posted_at=days_ago(n).astimezone(ZoneInfo("UTC"))) for n in (0, 1)]
    groups = group_by_age(jobs, NOW)
    assert list(groups) == ["last 24 hours", "24–48 hours"]
    assert [len(g) for g in groups.values()] == [1, 1]


# --- eligibility flags --------------------------------------------------------------------------

README = """| Company | Role | Location | Application | Age |
|---|---|---|---|---|
| Acme | Intern A 🇺🇸 | Austin, TX | [Apply](https://example.com/a) | 0d |
| Acme | Intern B 🛂 🎓 | Austin, TX | [Apply](https://example.com/b) | 0d |
| Acme | Intern C | Austin, TX | [Apply](https://example.com/c) | 0d |
"""


def test_the_connector_captures_marks_as_flags():
    jobs, _ = parse_readme(README, DEMO_TZ, NOW.date(), RepoStats(repo="x"))
    assert [(j.title, j.flags) for j in jobs] == [
        ("Intern A", ["citizenship"]), ("Intern B", ["advanced_degree", "no_sponsorship"]),
        ("Intern C", [])]


def test_marks_from_both_lists_are_kept_for_one_listing():
    class Web:
        status_code = 200

        def get(self, url, **kw):
            mark = "🇺🇸" if "/a/one/" in url else "🛂"
            self.content = README.replace("Intern C", f"Intern C {mark}").encode()
            return self

    found = GitHubJobsSource(["a/one", "b/two"], DEMO_TZ, NOW, session=Web()).fetch(NOW, NOW)
    flags = {j.title: j.flags for j in found.jobs}
    assert flags["Intern C"] == ["citizenship", "no_sponsorship"]


def test_flags_never_hide_a_listing():
    jobs = [job(flags=["citizenship", "no_sponsorship", "advanced_degree"])]
    assert filter_jobs(jobs, PROFILE, NOW) == jobs


def test_flags_are_stored_and_old_databases_migrate(tmp_path):
    path = tmp_path / "v7.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for sql in MIGRATIONS[:7]:
        old.executescript(sql)
    old.execute("PRAGMA user_version = 7")
    old.commit()
    old.close()
    store = Store(str(path))
    listing = job(flags=["citizenship", "no_sponsorship"])
    store.upsert_job(listing, NOW)
    assert store.get_jobs(NOW)[0].flags == ["citizenship", "no_sponsorship"]
    store.upsert_job(listing.model_copy(update={"flags": []}), NOW)
    assert store.get_jobs(NOW)[0].flags == []


# --- command ------------------------------------------------------------------------------------

def test_compass_jobs_demo(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    assert cli.main(["jobs", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "14 listings: US or US-remote, Summer 2027 internships, posted within 48 h" in out
    assert "From 19 saved, 17 after removing duplicates" in out
    assert "## Last 24 hours (8)" in out and "## 24–48 hours (6)" in out
    assert "[no visa sponsorship]" in out and "github, greenhouse" in out
    assert out.count("Example Robotics: Software Engineer Intern") == 1
    assert "Toronto" not in out


def test_since_widens_the_window(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    assert cli.main(["jobs", "--demo", "--since", "7d"]) == 0
    out = capsys.readouterr().out
    assert "posted within 7 d" in out and "## Older" in out and "Machine Learning Intern" in out
    assert "1 outside the US" in out and "Toronto" not in out


@pytest.mark.parametrize("since", ["48", "h", "-2h", "0d", "2w"])
def test_since_rejects_other_forms(monkeypatch, since):
    monkeypatch.chdir(REPO)
    with pytest.raises(SystemExit):
        cli.main(["jobs", "--demo", f"--since={since}"])


def test_compass_jobs_without_listings_or_profile(tmp_path, monkeypatch, capsys):
    (tmp_path / "config.yaml").write_text((REPO / "config.yaml").read_text())
    monkeypatch.chdir(tmp_path)
    assert cli.main(["jobs"]) == 1
    assert "profile.yaml not found" in capsys.readouterr().err
    (tmp_path / "profile.yaml").write_text((REPO / "profile.example.yaml").read_text())
    assert cli.main(["jobs"]) == 1
    assert "compass jobs-check" in capsys.readouterr().err

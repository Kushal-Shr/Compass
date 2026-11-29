"""GitHub internship lists (step 2.5), against made-up READMEs shaped like the real ones."""

from datetime import date, datetime
from pathlib import Path

import pytest
import requests

from compass import cli
from compass.config import Config, load_config
from compass.connectors.jobs_github import (
    GitHubJobsSource, RepoStats, clean_url, parse_posted, parse_readme,
)
from compass.demo import DEMO_TODAY, DEMO_TZ
from compass.store import Store

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures" / "jobs_github"
NOW = datetime(2026, 11, 28, 15, 0, tzinfo=DEMO_TZ)
TODAY = NOW.date()


def parse(name: str):
    stats = RepoStats(repo=name)
    jobs, recognised = parse_readme((FIXTURES / name).read_text(), DEMO_TZ, TODAY, stats)
    assert recognised
    return jobs, stats


def rows(jobs):
    return [(j.company, j.title, j.location, j.posted_at.date() if j.posted_at else None)
            for j in jobs]


def test_html_table():
    jobs, stats = parse("html.md")
    assert rows(jobs) == [
        ("Acme & Sons", "Software Engineer Intern", "Seattle, WA; Austin, TX; Remote in USA",
         date(2026, 11, 26)),
        ("Acme & Sons", "Data Intern", "Boston, MA", date(2026, 10, 29)),
        ("Globex", "Security Intern", "Toronto, ON, Canada", date(2026, 11, 28)),
    ]
    assert (stats.closed, stats.unreadable) == (1, 1)  # the 🔒 row and the javascript: link
    assert [j.remote for j in jobs] == [True, False, False]
    assert jobs[0].url == "https://jobs.example.com/apply/1?gh_jid=77"  # first link, no tracking


def test_markdown_table():
    jobs, stats = parse("markdown.md")
    assert rows(jobs) == [
        ("Hooli", "Backend Intern", "Austin, TX; San Jose, CA", date(2026, 11, 28)),
        ("Hooli", "ML Intern", "New York, NY; Remote", date(2025, 12, 3)),
        ("Vandelay", "Export Intern | Logistics", "Chicago, IL", date(2026, 1, 5)),
        ("Wonka", "Candy Intern", "Remote", None),
    ]
    assert (stats.closed, stats.unreadable) == (1, 2)  # the broken row and its orphaned ↳


def test_arrow_rows_take_the_company_above_even_when_that_row_is_closed():
    assert parse("html.md")[0][2].company == "Globex"
    assert parse("markdown.md")[0][2].company == "Vandelay"


def test_closed_rows_are_skipped():
    titles = [j.title for name in ("html.md", "markdown.md") for j in parse(name)[0]]
    assert "Platform Intern" not in titles and "Import Intern" not in titles


def test_columns_are_found_by_name_and_other_tables_ignored():
    jobs, stats = parse("salary.md")
    assert [(j.company, j.url) for j in jobs] == [
        ("Umbrella", "https://careers.example.com/1"), ("Tyrell", "https://careers.example.com/2")]
    assert stats.unreadable == 0


@pytest.mark.parametrize("text, expected", [
    ("0d", date(2026, 11, 28)),
    ("2d", date(2026, 11, 26)),
    ("3w", date(2026, 11, 7)),
    ("2mo", date(2026, 9, 29)),
    ("1y", date(2025, 11, 28)),
    ("Nov 28", date(2026, 11, 28)),
    ("Nov 29", date(2026, 11, 28)),   # a day ahead: the list's time zone, clamped to today
    ("Dec 03", date(2025, 12, 3)),    # otherwise a "future" date is last year's
    ("December 3", date(2025, 12, 3)),
    ("Feb 29", date(2024, 2, 29)),
    ("Aug 2022", date(2022, 8, 1)),
    ("soon", None),
    ("Foo 12", None),
    ("", None),
])
def test_dates(text, expected):
    assert parse_posted(text, TODAY) == expected


def test_a_date_early_in_january_keeps_december_in_last_year():
    assert parse_posted("Dec 31", date(2027, 1, 2)) == date(2026, 12, 31)


def test_posted_at_is_local_midnight():
    posted = parse("html.md")[0][0].posted_at
    assert (posted.hour, posted.minute, posted.tzinfo) == (0, 0, DEMO_TZ)


@pytest.mark.parametrize("url, expected", [
    ("https://a.example/j?utm_source=x&utm_medium=y", "https://a.example/j"),
    ("https://a.example/j?s=y&ref=Simplify", "https://a.example/j?s=y"),
    ("https://a.example/j?ref=abc#apply", "https://a.example/j?ref=abc#apply"),
    ("javascript:alert(1)", ""), ("mailto:a@example.com", ""), ("/relative", ""),
])
def test_clean_url(url, expected):
    assert clean_url(url) == expected


# --- the source ---------------------------------------------------------------------------------

class Response:
    def __init__(self, status: int, text: str = ""):
        self.status_code, self.content = status, text.encode()


class Session:
    """Replies by repo name. A list of replies is used one per request."""

    def __init__(self, replies: dict):
        self.replies, self.calls = replies, []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        repo = "/".join(url.split("/")[3:5])
        reply = self.replies[repo]
        if isinstance(reply, list):
            reply = reply.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def ok(name: str) -> Response:
    return Response(200, (FIXTURES / name).read_text())


def source(replies: dict) -> tuple[GitHubJobsSource, Session]:
    session = Session(replies)
    return GitHubJobsSource(list(replies), DEMO_TZ, NOW, session=session,
                            sleep=lambda _: None), session


def test_fetch_reads_every_repo_with_stats_and_no_credentials():
    s, session = source({"a/html": ok("html.md"), "b/md": ok("markdown.md")})
    result = s.fetch(NOW, NOW)
    assert result.ok and result.source == "github" and len(result.jobs) == 7
    html = s.last_stats[0]
    assert (html.open, html.recent, html.two_days, html.closed) == (3, 1, 1, 1)
    assert s.last_stats[1].undated == 1
    url, kwargs = session.calls[0]
    assert url == "https://raw.githubusercontent.com/a/html/HEAD/README.md"
    assert "headers" not in kwargs and "auth" not in kwargs and kwargs["timeout"]


def test_ids_are_stable_prefixed_and_a_listing_on_two_lists_is_kept_once():
    s, _ = source({"a/one": ok("html.md"), "b/two": ok("html.md")})
    first, again = s.fetch(NOW, NOW).jobs, s.fetch(NOW, NOW).jobs
    assert [j.id for j in first] == [j.id for j in again]
    assert len(first) == len({j.id for j in first}) == 3
    assert all(j.id.startswith("job:github:") for j in first)


def test_parsed_jobs_go_into_the_store_once():
    s, _ = source({"a/html": ok("html.md")})
    store = Store(":memory:")
    assert [store.upsert_job(j, NOW) for j in s.fetch(NOW, NOW).jobs] == [True] * 3
    assert [store.upsert_job(j, NOW) for j in s.fetch(NOW, NOW).jobs] == [False] * 3


@pytest.mark.parametrize("bad, message", [
    (Response(404), "HTTP 404"),
    (Response(200, "# The list moved"), "no listings table"),
    ([requests.Timeout(), requests.Timeout()], "no response"),
])
def test_one_bad_repo_does_not_lose_the_others(bad, message):
    s, _ = source({"a/bad": bad, "b/good": ok("html.md")})
    result = s.fetch(NOW, NOW)
    assert result.ok and len(result.jobs) == 3
    assert message in s.last_stats[0].error


def test_error_only_when_every_repo_fails():
    s, _ = source({"a/bad": Response(404), "b/bad": Response(500)})
    result = s.fetch(NOW, NOW)
    assert not result.ok and "a/bad: HTTP 404" in result.error and result.jobs == []


@pytest.mark.parametrize("first", [Response(503), requests.ConnectionError()])
def test_one_retry_on_server_error_or_no_response(first):
    s, session = source({"a/html": [first, ok("html.md")]})
    assert len(s.fetch(NOW, NOW).jobs) == 3
    assert len(session.calls) == 2


# --- settings and command -----------------------------------------------------------------------

def test_config_lists_the_repos_and_rejects_urls():
    config = load_config(REPO / "config.yaml")
    assert "SimplifyJobs/Summer2027-Internships" in config.jobs.github_repos
    data = config.model_dump()
    data["jobs"] = {"github_repos": ["https://example.com/x"]}
    with pytest.raises(ValueError):
        Config.model_validate(data)


def test_jobs_check_demo_needs_no_network(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    monkeypatch.setattr(requests, "Session", lambda: pytest.fail("demo opened a web session"))
    assert cli.main(["jobs-check", "--demo"]) == 0
    out = capsys.readouterr().out
    line = next(l for l in out.splitlines() if l.startswith("demo/internships"))
    assert line.split()[1:] == ["16", "14", "1", "1", "0"]
    assert "19 listings read, 15 posted today or yesterday, 19 new" in out
    assert DEMO_TODAY.date() == date(2026, 11, 30)

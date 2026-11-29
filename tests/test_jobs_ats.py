"""Greenhouse and Lever (step 2.6), against made-up responses shaped like the real APIs."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import requests

from compass import cli
from compass.config import load_config
from compass.connectors.jobs_ats import AtsJobsSource, board_from_url, is_internship
from compass.connectors.jobs_github import GitHubJobsSource
from compass.demo import DEMO_TZ
from compass.models import Job, JobBoard
from compass.orchestrator import collect_job_boards, fetch_jobs
from compass.store import Store

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures" / "jobs_ats"
CONFIG = load_config(REPO / "config.yaml")
NOW = datetime(2026, 11, 28, 15, 0, tzinfo=DEMO_TZ)


class Response:
    def __init__(self, status: int = 200, body=None):
        self.status_code = status
        self.content = (body if isinstance(body, str) else json.dumps(body)).encode()

    def json(self):
        return json.loads(self.content)


def fixture(name: str) -> Response:
    return Response(200, (FIXTURES / name).read_text())


class Session:
    """Replies by a piece of the URL. Unknown URLs are 404, like a closed board."""

    def __init__(self, replies: dict | None = None):
        self.replies, self.urls = replies or {}, []

    def get(self, url, **kwargs):
        assert kwargs.get("timeout") and "headers" not in kwargs and "auth" not in kwargs
        self.urls.append(url)
        for part, reply in self.replies.items():
            if part in url:
                if isinstance(reply, Exception):
                    raise reply
                return reply
        return Response(404, {"status": 404})


def board(name: str, provider: str = "greenhouse", company: str = "") -> JobBoard:
    return JobBoard(provider=provider, board=name, company=company)


def source(boards, session, **kw) -> AtsJobsSource:
    kw.setdefault("sleep", lambda _: None)
    return AtsJobsSource(boards, DEMO_TZ, session=session, **kw)


# --- board names --------------------------------------------------------------------------------

@pytest.mark.parametrize("url, expected", [
    ("https://boards.greenhouse.io/acme/jobs/1", ("greenhouse", "acme")),
    ("https://job-boards.greenhouse.io/Acme/jobs/1?gh_src=x", ("greenhouse", "acme")),
    ("https://job-boards.eu.greenhouse.io/acme/jobs/1", ("greenhouse", "acme")),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=1", ("greenhouse", "acme")),
    ("https://jobs.lever.co/Globex/aaaa/apply", ("lever", "Globex")),
    ("https://jobs.eu.lever.co/globex/aaaa", ("lever_eu", "globex")),
    ("https://boards.greenhouse.io/embed/job_app?token=1", None),
    ("https://jobs.lever.co/", None),
    ("https://jobs.lever.co/..%2F..%2Fetc/1", None),
    ("https://careers.example.com/apply?gh_jid=5", None),
    ("https://greenhouse.io.example.com/acme", None),
    ("https://example.com/jobs.lever.co/acme", None),
])
def test_board_names_from_links(url, expected):
    assert board_from_url(url) == expected


@pytest.mark.parametrize("title, expected", [
    ("Software Engineer Intern", True), ("2027 Internship - Layout", True),
    ("INTERNS - Platform", True), ("Intern, Data", True), ("Data Science Internships", True),
    ("Internal Tools Engineer", False), ("International Sales", False),
    ("Account Director", False),
])
def test_internship_titles(title, expected):
    assert is_internship(title) is expected


# --- parsing ------------------------------------------------------------------------------------

def test_greenhouse_keeps_internships_and_reads_their_fields():
    s = source([board("acme", company="Acme")], Session({"greenhouse": fixture("greenhouse.json")}))
    jobs = {j.id: j for j in s.fetch(NOW, NOW).jobs}
    assert list(jobs) == ["job:greenhouse:101", "job:greenhouse:102", "job:greenhouse:105"]
    first = jobs["job:greenhouse:101"]
    assert (first.company, first.source, first.location, first.remote) == (
        "Acme", "greenhouse", "Remote - US", True)  # the list's company name wins
    assert first.url == "https://job-boards.greenhouse.io/acme/jobs/101"
    assert first.posted_at == datetime(2026, 11, 27, 21, 30, tzinfo=DEMO_TZ)  # first published
    assert jobs["job:greenhouse:102"].title == "Data Internship, Summer 2027"
    assert jobs["job:greenhouse:102"].posted_at.date().isoformat() == "2026-11-20"  # updated
    assert jobs["job:greenhouse:105"].posted_at is None


def test_lever_keeps_internships_and_reads_their_fields():
    s = source([board("globex", "lever")], Session({"lever": fixture("lever.json")}))
    first, second = s.fetch(NOW, NOW).jobs
    assert (first.id, first.company, first.source) == ("job:lever:aaaa-1111", "globex", "lever")
    assert (first.location, first.remote) == ("New York, NY; Boston, MA", True)
    assert first.posted_at.timestamp() == 1795910400
    assert (second.location, second.remote, second.posted_at) == ("Denver, CO", False, None)


def test_each_provider_uses_its_own_address():
    session = Session()
    source([board("a"), board("b", "lever"), board("c", "lever_eu")], session).fetch(NOW, NOW)
    assert session.urls == [
        "https://boards-api.greenhouse.io/v1/boards/a/jobs",
        "https://api.lever.co/v0/postings/b?mode=json",
        "https://api.eu.lever.co/v0/postings/c?mode=json"]


# --- limits and failures ------------------------------------------------------------------------

def test_per_run_limit_and_a_pause_between_boards():
    session, pauses = Session(), []
    s = source([board(f"b{i}") for i in range(10)], session, max_boards=3, sleep=pauses.append)
    s.fetch(NOW, NOW)
    assert len(session.urls) == 3 and [b.board for b in s.attempted] == ["b0", "b1", "b2"]
    assert len(pauses) == 2 and all(p > 0 for p in pauses)


@pytest.mark.parametrize("reply, message", [
    (Response(404, {}), "HTTP 404"),
    (Response(200, "<html>"), "unexpected response"),
    (Response(200, {"nothing": 1}), "unexpected response"),
    (requests.Timeout(), "no response"),
])
def test_a_failing_board_does_not_lose_the_others(reply, message):
    session = Session({"/bad/": reply, "/acme/": fixture("greenhouse.json")})
    s = source([board("bad"), board("acme")], session)
    result = s.fetch(NOW, NOW)
    assert result.ok and len(result.jobs) == 3
    assert message in s.last_stats[0].error and len(s.attempted) == 2


def test_error_only_when_no_board_can_be_read():
    result = source([board("a"), board("b")], Session()).fetch(NOW, NOW)
    assert not result.ok and "2 tried" in result.error
    assert source([], Session()).fetch(NOW, NOW).ok  # nothing to check isn't an error


def test_stops_after_several_silent_boards():
    s = source([board(f"b{i}") for i in range(9)], Session({"boards": requests.ConnectionError()}))
    s.fetch(NOW, NOW)
    assert len(s.attempted) == 5 and "didn't respond" in s.stopped


def test_stops_on_a_rate_limit_and_retries_that_board_next_time():
    session = Session({"/b1/": Response(429, {}), "greenhouse": fixture("greenhouse.json")})
    s = source([board("b0"), board("b1"), board("b2")], session)
    assert len(s.fetch(NOW, NOW).jobs) == 3
    assert [b.board for b in s.attempted] == ["b0"] and "429" in s.stopped
    assert len(session.urls) == 2


# --- watch list ---------------------------------------------------------------------------------

def listing(n: int, url: str, company: str = "Acme") -> Job:
    return Job(id=f"job:github:{n}", company=company, title="Intern", source="github", url=url)


def test_boards_are_collected_from_stored_links_once():
    store = Store(":memory:")
    store.upsert_jobs([
        listing(1, "https://boards.greenhouse.io/acme/jobs/1"),
        listing(2, "https://job-boards.greenhouse.io/acme/jobs/2"),
        listing(3, "https://jobs.lever.co/globex/a/apply", "Globex"),
        listing(4, "https://careers.example.com/4"),
    ], NOW)
    assert collect_job_boards(store, NOW) == 2
    assert collect_job_boards(store, NOW) == 0
    assert {(b.provider, b.board, b.company) for b in store.get_job_boards()} == {
        ("greenhouse", "acme", "Acme"), ("lever", "globex", "Globex")}


def test_boards_are_checked_longest_unchecked_first():
    store = Store(":memory:")
    boards = [board(n) for n in "abcd"]
    store.add_job_boards(boards, NOW)
    store.mark_boards_checked([boards[0]], NOW - timedelta(days=1))
    store.mark_boards_checked([boards[1]], NOW - timedelta(days=3))
    assert [b.board for b in store.get_job_boards()] == ["c", "d", "b", "a"]
    assert [b.board for b in store.get_job_boards(limit=2)] == ["c", "d"]


class Lists:
    """Stands in for the GitHub lists, with links to three boards."""

    name = "github"

    def fetch(self, start, end):
        from compass.connectors.base import SourceResult
        return SourceResult(source=self.name, jobs=[
            listing(i, f"https://boards.greenhouse.io/{name}/jobs/{i}")
            for i, name in enumerate(["aaa", "bbb", "ccc"])])


def test_runs_take_turns_through_the_boards():
    config = CONFIG.model_copy(update={"jobs": CONFIG.jobs.model_copy(
        update={"max_boards_per_run": 2})})
    store, session = Store(":memory:"), Session()

    def ats(due):
        return source(due, session, max_boards=2)

    first = fetch_jobs(Lists(), ats, store, config, NOW)
    second = fetch_jobs(Lists(), ats, store, config, NOW + timedelta(days=1))
    assert (first.boards_known, first.boards_checked, first.new) == (3, 2, 3)
    assert second.new == 0
    assert [u.split("/")[-2] for u in session.urls] == ["aaa", "bbb", "ccc", "aaa"]


def test_board_listings_are_saved_and_a_failed_source_adds_nothing():
    store = Store(":memory:")
    good = Session({"greenhouse": fixture("greenhouse.json")})
    run = fetch_jobs(Lists(), lambda due: source(due, good), store, CONFIG, NOW)
    assert run.new == 6 and len(store.get_jobs(NOW)) == 6

    broken = GitHubJobsSource(["a/b"], DEMO_TZ, NOW, session=Session())  # 404
    other = Store(":memory:")
    run = fetch_jobs(broken, lambda due: source(due, good), other, CONFIG, NOW)
    assert not run.results[0].ok and run.new == 0 and other.get_jobs(NOW) == []


def test_batch_upsert_counts_new_listings_only():
    store = Store(":memory:")
    assert store.upsert_jobs([listing(1, "u"), listing(2, "u")], NOW) == 2
    assert store.upsert_jobs([listing(2, "u"), listing(3, "u")], NOW) == 1


# --- command ------------------------------------------------------------------------------------

def test_jobs_check_demo_shows_both_job_boards(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    monkeypatch.setattr(requests, "Session", lambda: pytest.fail("demo opened a web session"))
    assert cli.main(["jobs-check", "--demo"]) == 0
    out = capsys.readouterr().out
    table = {line.split()[0]: line.split()[1:] for line in out.splitlines()
             if line.startswith(("Greenhouse", "Lever"))}
    assert table == {"Greenhouse": ["1", "0", "2", "1", "0"], "Lever": ["1", "0", "1", "0", "1"]}
    assert "Checked 2 of 2 known boards" in out

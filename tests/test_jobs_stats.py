"""Source stats (step 4.1): what each source adds, and `compass jobs-stats`."""

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from compass import cli
from compass.demo import DEMO_TZ
from compass.engine.jobs import SourceCount, dedupe, source_stats
from compass.models import Internships, Job
from compass.store import Store

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 3, 7, 0, tzinfo=DEMO_TZ)


def job(n, source="github", company=None, posted=0, **kw) -> Job:
    """A listing posted `posted` days ago (day only). Each `n` is a different company."""
    fields = dict(id=f"job:{source}:{n}", source=source, company=company or f"Company {n}",
                  title="Software Engineer Intern", location="Austin, TX",
                  url=f"https://example.com/{source}/{n}",
                  posted_at=(NOW - timedelta(days=posted)).replace(hour=0, minute=0))
    return Job(**(fields | kw))


def daily(*picks: Job) -> Internships:
    return Internships(picks=list(picks), min_score=30, wanted=10, selected_at=NOW)


# By hand: A is on github and greenhouse, B and C only on github, D only on lever.
A_GITHUB = job("a1", company="Acme")
A_BOARD = job("a2", "greenhouse", company="Acme")
B = job("b")
C = job("c", posted=3)
D = job("d", "lever")
JOBS = [A_GITHUB, A_BOARD, B, C, D]


def test_counts_match_a_hand_made_example():
    picks = [job_ for job_ in dedupe(JOBS) if job_.company in ("Acme", "Company b", "Company d")]
    found = source_stats(JOBS, [daily(*picks)], NOW, 14)
    assert found.sources == [
        SourceCount("github", found=3, only=2, listed=2, only_listed=1),
        SourceCount("greenhouse", found=1, only=0, listed=1, only_listed=0),
        SourceCount("lever", found=1, only=1, listed=1, only_listed=1),
    ]
    assert (found.jobs, found.listed, found.undated) == (4, 3, 0)


def test_a_job_found_by_two_sources_is_unique_for_neither():
    found = source_stats([A_GITHUB, A_BOARD], [], NOW, 14)
    assert [(r.source, r.found, r.only) for r in found.sources] == [
        ("github", 1, 0), ("greenhouse", 1, 0)]
    assert found.jobs == 1


def test_a_pick_counts_whichever_copy_was_saved():
    """A list saved before a second source found the job holds only the first copy's ID."""
    old_pick = A_GITHUB  # no `ids`, as lists saved before this step
    found = source_stats([A_GITHUB, A_BOARD], [daily(old_pick)], NOW, 14)
    assert [r.listed for r in found.sources] == [1, 1] and found.listed == 1


def test_a_job_on_two_days_lists_counts_once():
    found = source_stats([B], [daily(B), daily(B)], NOW, 14)
    assert found.sources == [SourceCount("github", 1, 1, 1, 1)] and found.listed == 1


def test_two_listings_from_one_source_are_one_job():
    again = job("b2", company=B.company)
    found = source_stats([B, again], [], NOW, 14)
    assert found.sources == [SourceCount("github", 1, 1, 0, 0)]


def test_only_jobs_posted_in_the_window_count():
    today, edge, outside = job(1), job(2, posted=2), job(3, posted=3)
    undated = job(4, posted_at=None)
    found = source_stats([today, edge, outside, undated], [daily(outside, edge)], NOW, 3)
    assert (found.jobs, found.listed, found.undated) == (2, 1, 1)


def test_nothing_recent_gives_no_rows():
    assert source_stats([job(1, posted=30)], [], NOW, 14).sources == []


def test_dedupe_records_every_merged_id():
    [merged] = dedupe([A_GITHUB, A_BOARD])
    assert merged.ids == ["job:github:a1", "job:greenhouse:a2"]
    assert dedupe([merged])[0].ids == merged.ids


def test_saved_lists_are_read_from_a_date():
    store = Store(":memory:")
    for day in (1, 2, 3):
        store.save_internships(date(2026, 12, day), daily(B))
    found = store.get_internship_lists(date(2026, 12, 2))
    assert list(found) == [date(2026, 12, 2), date(2026, 12, 3)]
    assert found[date(2026, 12, 2)] == daily(B)


# --- command ------------------------------------------------------------------------------------

def test_compass_jobs_stats_demo(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    assert cli.main(["jobs-stats", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "Jobs posted in the last 14 days: 17 after merging duplicates." in out
    assert "holding 12 of these jobs" in out
    rows = {line.split()[0]: line.split()[1:] for line in out.splitlines() if line.strip()}
    assert set(rows) >= {"github", "greenhouse", "lever"}
    for source in ("github", "greenhouse", "lever"):
        found, only, listed, only_listed = map(int, rows[source])
        assert only <= found and only_listed <= listed <= found


def test_jobs_stats_reads_the_saved_database(tmp_path, monkeypatch, capsys):
    (tmp_path / "config.yaml").write_text((REPO / "config.yaml").read_text())
    monkeypatch.chdir(tmp_path)
    assert cli.main(["jobs-stats"]) == 1
    assert "compass jobs-check" in capsys.readouterr().err
    now = datetime.now(DEMO_TZ)
    with Store("compass.db") as store:
        store.upsert_job(job(1, posted_at=now), now)
    assert cli.main(["jobs-stats", "--days", "1"]) == 0  # needs no profile
    out = capsys.readouterr().out
    assert "in the last day: 1 after merging" in out and "No daily list saved since" in out


@pytest.mark.parametrize("days", ["0", "-1", "two", "1.5", "366"])
def test_days_must_be_a_sensible_number(days):
    with pytest.raises(SystemExit):
        cli.main(["jobs-stats", "--demo", f"--days={days}"])

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from compass.models import Job
from compass.store import Store

NOW = datetime(2026, 11, 30, 7, 0, tzinfo=ZoneInfo("America/Chicago"))
POSTED = NOW - timedelta(hours=5)


def job(n: int = 1, **kw) -> Job:
    fields = dict(id=f"job:demo:{n}", company="Example Co", title="Software Engineer Intern",
                  source="demo", location="Austin, TX", url="https://example.com/jobs/1",
                  season="Summer 2027", posted_at=POSTED)
    return Job(**(fields | kw))


def stored(store: Store) -> Job:
    [only] = store.get_jobs(NOW - timedelta(days=30))
    return only


def test_inserting_twice_returns_true_then_false_and_keeps_first_seen():
    store = Store(":memory:")
    assert store.upsert_job(job(), NOW) is True
    assert store.upsert_job(job(), NOW + timedelta(days=1)) is False
    assert stored(store).first_seen == NOW


def test_job_round_trips_with_utc_times():
    store = Store(":memory:")
    original = job(remote=True)
    store.upsert_job(original, NOW)
    found = stored(store)
    assert found == original.model_copy(update={"first_seen": NOW})
    assert found.posted_at.tzinfo == timezone.utc
    assert (found.score, found.reason) == (None, "")


def test_seeing_it_again_refreshes_details_but_keeps_the_score():
    store = Store(":memory:")
    store.upsert_job(job(score=82, reason="Fits data work"), NOW)
    store.upsert_job(job(title="SWE Intern", location="Remote", remote=True), NOW)
    found = stored(store)
    assert (found.title, found.location, found.remote) == ("SWE Intern", "Remote", True)
    assert (found.score, found.reason) == (82, "Fits data work")


@pytest.mark.parametrize("first, again, kept", [
    (POSTED, POSTED + timedelta(days=2), POSTED),          # a later date never freshens it
    (POSTED, POSTED - timedelta(days=2), POSTED - timedelta(days=2)),
    (POSTED, None, POSTED),
    (None, POSTED, POSTED),
    (None, None, None),
])
def test_earliest_posted_at_wins(first, again, kept):
    store = Store(":memory:")
    store.upsert_job(job(posted_at=first), NOW)
    store.upsert_job(job(posted_at=again), NOW)
    assert stored(store).posted_at == kept


def test_get_jobs_since_uses_first_seen_newest_first():
    store = Store(":memory:")
    store.upsert_job(job(1), NOW - timedelta(days=3))
    store.upsert_job(job(2), NOW - timedelta(hours=48))
    store.upsert_job(job(3), NOW)
    assert [j.id for j in store.get_jobs(NOW - timedelta(hours=48))] == ["job:demo:3", "job:demo:2"]


def test_naive_times_are_refused():
    store = Store(":memory:")
    with pytest.raises(ValueError):
        store.upsert_job(job(posted_at=datetime(2026, 11, 30)), NOW)
    with pytest.raises(ValueError):
        store.upsert_job(job(), datetime(2026, 11, 30))

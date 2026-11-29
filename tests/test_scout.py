"""The scout agent (step 2.8) with fake models. No network, no credentials."""

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from compass import cli
from compass.agents.llm import LLM, BudgetExceeded, LLMError
from compass.agents.scout import BATCH, Fits, Verdicts, scout, select_daily
from compass.config import load_config, load_profile
from compass.demo import DEMO_TZ
from compass.engine.jobs import dedupe
from compass.models import Job
from compass.orchestrator import scout_listings
from compass.store import MIGRATIONS, SCHEMA, Store

REPO = Path(__file__).resolve().parent.parent
PROFILE = load_profile(REPO / "profile.example.yaml").model_copy(
    update={"work_authorization": "VISA-MARKER", "graduation": "2029-05"})
NOW = datetime(2026, 12, 3, 7, 0, tzinfo=DEMO_TZ)
EPOCH = NOW - timedelta(days=400)


def job(n: int, **kw) -> Job:
    fields = dict(id=f"job:github:{n}", company=f"Company {n}", title="Software Engineer Intern",
                  location="Austin, TX", source="github", url=f"https://example.com/jobs/{n}",
                  posted_at=NOW - timedelta(hours=1))
    return Job(**(fields | kw))


class FakeLLM:
    """Keeps and scores everything unless told otherwise. Records each call."""

    def __init__(self, drop=(), score=lambda title: 75, fail=None):
        self.drop, self.score, self.fail = set(drop), score, fail or {}
        self.calls: list[SimpleNamespace] = []

    def call(self, agent, system, prompt, schema=None, **kw):
        listings = json.loads(prompt)["listings"]
        self.calls.append(SimpleNamespace(agent=agent, system=system, prompt=prompt,
                                          listings=listings, schema=schema, kw=kw))
        if error := self.fail.get(len(self.calls)):
            raise error
        if schema is Verdicts:
            return Verdicts(results=[
                {"n": x["n"], "keep": x["company"] not in self.drop, "reason": "Other field"}
                for x in listings])
        return Fits(results=[{"n": x["n"], "score": self.score(x["title"]),
                              "reason": "Matches your Python."} for x in listings])

    def sent(self, agent) -> list[str]:
        return [x["company"] for c in self.calls if c.agent == agent for x in c.listings]


def stored(store: Store) -> dict[str, Job]:
    return {j.id: j for j in store.get_jobs(EPOCH)}


# --- the two passes -----------------------------------------------------------------------------

def test_kept_listings_are_scored_and_dropped_ones_are_not():
    llm = FakeLLM(drop={"Company 2"})
    found = scout([job(1), job(2)], PROFILE, llm)
    one, two = found.jobs
    assert (one.screen, one.score, one.reason) == ("keep", 75, "Matches your Python.")
    assert (two.screen, two.score, two.reason) == ("drop", None, "Other field")
    assert (found.screened, found.scored, found.notes) == (2, 1, [])
    assert [c.agent for c in llm.calls] == ["scout_filter", "scout"]
    assert llm.sent("scout") == ["Company 1"]


def test_batches_are_at_most_30():
    llm = FakeLLM()
    found = scout([job(n) for n in range(65)], PROFILE, llm)
    assert BATCH == 30
    for agent in ("scout_filter", "scout"):
        assert [len(c.listings) for c in llm.calls if c.agent == agent] == [30, 30, 5]
    assert found.scored == 65
    assert len(set(llm.sent("scout"))) == 65  # each exactly once


def test_progress_is_reported_before_each_call():
    lines: list[str] = []
    scout([job(n) for n in range(35)], PROFILE, FakeLLM(), progress=lines.append)
    assert lines == ["Screening 1-30 of 35...", "Screening 31-35 of 35...",
                     "Scoring 1-30 of 35...", "Scoring 31-35 of 35..."]


def test_already_judged_jobs_are_not_sent_again():
    llm = FakeLLM()
    done = job(1, screen="keep", score=88, reason="Earlier")
    low = job(2, screen="keep", score=0, reason="Earlier")  # a zero is still a score
    dropped = job(3, screen="drop", reason="Earlier")
    kept_unscored = job(4, screen="keep")
    found = scout([done, low, dropped, kept_unscored, job(5)], PROFILE, llm)
    assert llm.sent("scout_filter") == ["Company 5"]
    assert llm.sent("scout") == ["Company 4", "Company 5"]
    assert found.jobs[:3] == [done, low, dropped]


def test_nothing_new_means_no_calls():
    llm = FakeLLM()
    scout([job(1, screen="keep", score=70), job(2, screen="drop")], PROFILE, llm)
    scout([], PROFILE, llm)
    assert llm.calls == []


def test_a_second_run_over_the_saved_listings_makes_no_calls():
    store = Store(":memory:")
    store.upsert_jobs([job(1), job(2)], NOW)
    first = FakeLLM(drop={"Company 2"})
    scout_listings(dedupe(store.get_jobs(EPOCH)), store, PROFILE, first)
    second = FakeLLM()
    again = scout_listings(dedupe(store.get_jobs(EPOCH)), store, PROFILE, second)
    assert second.calls == []
    assert sorted((j.score is None, j.screen) for j in again.jobs) == [(False, "keep"),
                                                                       (True, "drop")]


def test_a_new_copy_of_a_judged_job_is_not_sent():
    store = Store(":memory:")
    store.upsert_job(job(1, company="Acme"), NOW)
    scout_listings(dedupe(store.get_jobs(EPOCH)), store, PROFILE, FakeLLM(drop={"Acme"}))
    # The company's own board now lists the same job, and speaks for the merged listing.
    store.upsert_job(job(2, id="job:greenhouse:2", source="greenhouse", company="Acme"), NOW)
    [merged] = dedupe(store.get_jobs(EPOCH))
    assert (merged.id, merged.screen, merged.reason) == ("job:greenhouse:2", "drop", "Other field")
    llm = FakeLLM()
    scout_listings([merged], store, PROFILE, llm)
    assert llm.calls == []


# --- what's sent --------------------------------------------------------------------------------

def test_only_company_title_and_location_are_sent():
    llm = FakeLLM()
    scout([job(1, flags=["citizenship", "no_sponsorship", "advanced_degree"], remote=True,
               location="")], PROFILE, llm)
    for call in llm.calls:
        assert call.listings == [{"n": 1, "company": "Company 1",
                                  "title": "Software Engineer Intern", "location": "Remote"}]
        for hidden in ("example.com", "job:github", "citizenship\"", "no_sponsorship",
                       "advanced_degree"):
            assert hidden not in call.prompt


def test_eligibility_never_reaches_the_model_and_both_prompts_say_to_ignore_it():
    llm = FakeLLM()
    scout([job(1)], PROFILE, llm)
    first, second = llm.calls
    for call in (first, second):
        text = call.system + call.prompt
        assert "VISA-MARKER" not in text and "2029-05" not in text
        assert "visa\nsponsorship" in call.system and "degree level" in call.system
    assert "software engineering" in first.system
    assert "Python" not in first.system.split("The student wants:")[1]  # roles only
    assert "Teaching assistant" in second.system


# --- checking the reply -------------------------------------------------------------------------

def test_made_up_and_repeated_numbers_are_ignored_and_missing_ones_stay_unjudged():
    class Odd:
        def call(self, agent, system, prompt, schema=None, **kw):
            if schema is Verdicts:
                return Verdicts(results=[
                    {"n": 1, "keep": True, "reason": ""}, {"n": 1, "keep": False, "reason": "again"},
                    {"n": 9, "keep": False, "reason": ""}, {"n": 0, "keep": False, "reason": ""}])
            return Fits(results=[{"n": 1, "score": 61, "reason": "See https://x.example/t?k=1\nnow"}])

    found = scout([job(1), job(2)], PROFILE, Odd())
    one, two = found.jobs
    assert (one.screen, one.score, one.reason) == ("keep", 61, "See [link] now")
    assert (two.screen, two.score) == ("", None)
    assert found.notes == ["scout_filter gave no answer for 1 listing(s)"]


def test_a_failed_batch_stays_unjudged_and_the_rest_carry_on():
    saved: list[Job] = []
    llm = FakeLLM(fail={2: LLMError("bad reply")})
    found = scout([job(n) for n in range(65)], PROFILE, llm, save=saved.extend)
    assert found.screened == 35 and found.scored == 35
    assert sum(j.screen == "" for j in found.jobs) == 30
    assert found.notes == ["Claude call failed (bad reply)"]
    assert len(saved) == 70  # 35 verdicts, then 35 scores


def test_two_failures_in_a_row_stop_the_run():
    llm = FakeLLM(fail={n: LLMError("sign-in failed") for n in range(1, 10)})
    found = scout([job(n) for n in range(150)], PROFILE, llm)
    assert len(llm.calls) == 2
    assert found.notes == ["Claude call failed (sign-in failed)"]
    assert all(j.screen == "" and j.score is None for j in found.jobs)


def test_a_spent_budget_stops_that_pass_only():
    llm = FakeLLM(fail={1: BudgetExceeded("scout_filter: used up")})
    found = scout([job(1), job(2, screen="keep")], PROFILE, llm)
    assert [c.agent for c in llm.calls] == ["scout_filter", "scout"]
    assert llm.sent("scout") == ["Company 2"]
    assert found.notes == ["Daily budget reached (scout_filter: used up)"]


def test_answers_already_saved_survive_a_later_failure():
    store = Store(":memory:")
    store.upsert_jobs([job(n) for n in range(40)], NOW)
    llm = FakeLLM(fail={2: BudgetExceeded("filter"), 3: LLMError("down")})
    scout_listings(store.get_jobs(EPOCH), store, PROFILE, llm)
    assert sum(j.screen == "keep" for j in stored(store).values()) == 30


# --- through the real LLM layer -----------------------------------------------------------------

def reply(data: dict, model: str):
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=json.dumps(data))], model=model,
        stop_reason="end_turn", stop_details=None,
        usage=SimpleNamespace(input_tokens=900, output_tokens=100, cache_read_input_tokens=0,
                              cache_creation_input_tokens=0))


def test_each_pass_uses_its_own_model_schema_and_budget():
    replies = [reply({"results": [{"n": 1, "keep": True, "reason": "Software"}]}, "claude-haiku-5-5"),
               reply({"results": [{"n": 1, "score": 180, "reason": "Too high"}]}, "claude-sonnet-5-5"),
               reply({"results": [{"n": 1, "score": 80, "reason": "Fits"}]}, "claude-sonnet-5-5")]
    requests = []

    def create(**kw):
        requests.append(kw)
        return replies.pop(0)

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    store = Store(":memory:")
    llm = LLM(load_config(REPO / "config.yaml"), store, lambda: NOW, client=client)
    [found] = scout([job(1)], PROFILE, llm).jobs
    assert (found.score, found.reason) == (80, "Fits")  # 180 failed the schema and was retried
    assert [r["model"] for r in requests] == ["claude-haiku-5-5"] + ["claude-sonnet-5-5"] * 2
    assert all(r["output_config"]["format"]["type"] == "json_schema" for r in requests)
    assert "fallbacks" not in requests[0]
    assert store.llm_cost_since(NOW, ("scout_filter", "scout")) > 0
    assert store.llm_cost_since(NOW + timedelta(seconds=1), ("scout",)) == 0


# --- picking ------------------------------------------------------------------------------------

def test_select_daily_never_goes_below_the_minimum_even_with_fewer_than_ten():
    jobs = [job(n, score=s) for n, s in enumerate([95, 60, 59, 0, 72])] + [
        job(10), job(11, screen="drop")]
    assert [j.score for j in select_daily(jobs, 60)] == [95, 72, 60]
    assert select_daily(jobs, 96) == []


def test_select_daily_takes_the_best_20_with_newer_ones_first_on_a_tie():
    jobs = [job(n, score=60 + n % 30) for n in range(50)]
    picked = select_daily(jobs, 60)
    assert len(picked) == 20
    assert [j.score for j in picked] == sorted((j.score for j in jobs), reverse=True)[:20]
    old = job(1, score=80, posted_at=NOW - timedelta(days=1))
    new = job(2, score=80)
    assert select_daily([old, new], 60) == [new, old]
    assert select_daily([old, new], 60, target=(0, 1)) == [new]


# --- store and settings -------------------------------------------------------------------------

def test_a_refetched_listing_keeps_its_verdict():
    store = Store(":memory:")
    store.upsert_job(job(1), NOW)
    store.save_judgements([job(1, screen="keep", score=70, reason="Fits")])
    store.upsert_job(job(1, title="SWE Intern"), NOW)
    found = stored(store)["job:github:1"]
    assert (found.title, found.screen, found.score, found.reason) == ("SWE Intern", "keep", 70,
                                                                      "Fits")


def test_version_8_database_gets_the_screen_column(tmp_path):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for sql in MIGRATIONS[:8]:
        old.executescript(sql)
    old.execute("PRAGMA user_version = 8")
    old.execute("INSERT INTO jobs (id, source, company, title, first_seen) VALUES "
                "('job:github:1', 'github', 'Acme', 'Intern', '2026-12-01T00:00:00+00:00')")
    old.commit()
    old.close()
    store = Store(str(path))
    assert store.version == len(MIGRATIONS)
    assert stored(store)["job:github:1"].screen == ""


def test_config_has_both_scout_agents_and_a_minimum_score():
    config = load_config(REPO / "config.yaml")
    assert config.models["scout_filter"].startswith("claude-haiku")
    assert config.models["scout"].startswith("claude-sonnet")
    assert {"scout_filter", "scout"} <= set(config.budgets)
    assert config.jobs.min_score == 30


# --- compass jobs --scored ----------------------------------------------------------------------

def test_demo_shows_scores_and_reasons_without_claude(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(REPO)
    monkeypatch.setattr(cli, "DB_PATH", str(tmp_path / "untouched.db"))
    assert cli.main(["jobs", "--demo", "--scored", "--since", "7d"]) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert "Claude isn't called" in out
    assert "Best matches: 13 of 13 scoring 30 or higher" in out
    assert "90  Example Robotics: Software Engineer Intern" in out
    assert "A software engineering role, matching your first target." in out
    assert "[no visa sponsorship]" in out  # flagged, and still picked
    assert "3 dropped by the first pass (--all lists them)" in out
    assert "Control systems work" not in out
    assert not (tmp_path / "untouched.db").exists()

    assert cli.main(["jobs", "--demo", "--scored", "--since", "7d", "--all"]) == 0
    out = capsys.readouterr().out
    assert "## Dropped by the first pass (3)" in out and "Control systems work" in out


def test_all_without_scored_is_refused(capsys):
    assert cli.main(["jobs", "--demo", "--all"]) == 1
    assert "--all goes with --scored" in capsys.readouterr().err


def test_a_claude_failure_is_reported_and_nothing_is_scored(monkeypatch, capsys, tmp_path):
    """The real path with Claude unavailable (tests block the client)."""
    monkeypatch.chdir(REPO)
    path = str(tmp_path / "compass.db")
    monkeypatch.setattr(cli, "DB_PATH", path)
    monkeypatch.setattr(cli, "load_profile", lambda _: PROFILE)
    Store(path).upsert_job(job(1, posted_at=datetime.now(DEMO_TZ) - timedelta(hours=1)),
                           datetime.now(DEMO_TZ))
    assert cli.main(["jobs", "--scored"]) == 1
    out, err = capsys.readouterr()
    assert "Screening 1-1 of 1..." in err
    assert "network disabled in tests" in err
    assert "Not judged yet: 1" in out
    assert stored(Store(path))["job:github:1"].screen == ""

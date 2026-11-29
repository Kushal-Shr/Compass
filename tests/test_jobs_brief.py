"""The internship section of the morning brief (step 2.9). Fake sources and a fake Claude."""

from datetime import timedelta

import pytest
import requests

from compass import cli
from compass.agents.demo_llm import DemoLLM
from compass.agents.llm import LLMError
from compass.agents.scout import select_daily
from compass.agents.writer import write_brief
from compass.config import load_config, load_profile
from compass.connectors.base import SourceResult
from compass.connectors.demo import DemoSource, demo_ats_source, demo_github_source
from compass.demo import DEMO_TODAY
from compass.engine.jobs import dedupe
from compass.models import Job
from compass.orchestrator import JobSearch, find_internships, morning
from compass.outputs.brief import BriefData, Internships, internship_lines, render_template
from compass.store import Store

from .test_jobs_filter import REPO, job
from .test_writer import FakeLLM, demo_data

NOW = DEMO_TODAY
TODAY = NOW.replace(hour=0)  # a day-only date, as the lists give it
YESTERDAY = TODAY - timedelta(days=1)
CONFIG = load_config(REPO / "config.yaml")
PROFILE = load_profile(REPO / "profile.example.yaml")


def search(github=None, llm=None) -> JobSearch:
    return JobSearch(github or demo_github_source(), demo_ats_source, PROFILE,
                     DemoLLM() if llm is None else llm)


def picks(n: int) -> list[Job]:
    return [job(company=f"Company {i}", score=90 - i, reason=f"Reason {i}.", posted_at=TODAY)
            for i in range(n)]


def with_jobs(found: Internships) -> BriefData:
    return demo_data().model_copy(update={"jobs": found})


def listed(found: list[Job], **kw) -> Internships:
    fields = dict(picks=found, qualified=len(found), min_score=60, wanted=10)
    return Internships(**(fields | kw))


class Lists:
    """A job-list source that returns fixed listings, or fails."""

    name = "github"

    def __init__(self, jobs=(), error=""):
        self.result = SourceResult(source=self.name, jobs=list(jobs), error=error)

    def fetch(self, start, end):
        return self.result


class Broken:
    name = "github"

    def fetch(self, start, end):
        raise TimeoutError("took too long")


def runs(store):
    return [tuple(r) for r in store.db.execute("SELECT status, errors FROM runs")]


# --- the section --------------------------------------------------------------------------------

def test_template_lists_every_selected_job_with_all_its_details():
    found = picks(11) + [job(company="Late Co", score=61, reason="Old one.", location="Boston, MA",
                             posted_at=YESTERDAY, flags=["no_sponsorship"])]
    text = render_template(with_jobs(listed(found)))
    section = text.split("## Internships", 1)[1]
    for j in found:
        assert f"**{j.score}** · **{j.company}**: {j.title} · {j.location}" in section
        assert f"  - {j.reason}" in section and f"[Apply]({j.url})" in section
    recent, older = section.split("### 24–48 hours")
    assert "### Last 24 hours" in recent and "Late Co" in older and "Late Co" not in recent
    assert "_no visa sponsorship_" in older
    assert "12 listings from the last 48 hours scored 60 or higher." in section
    assert "fewer than" not in section


def test_six_qualified_jobs_show_six_and_say_so():
    section = "\n".join(internship_lines(with_jobs(listed(picks(6)))))
    assert section.count("[Apply](") == 6
    assert "Only 6 listings from the last 48 hours scored 60 or higher, fewer than 10." in section


def test_none_qualified_and_more_than_shown():
    empty = "\n".join(internship_lines(with_jobs(listed([], unscored=4, notes=["no budget"]))))
    assert "No listings from the last 48 hours scored 60 or higher (fewer than 10)." in empty
    assert "Not scored yet, so not listed: 4." in empty and "Scoring problem: no budget." in empty
    assert "###" not in empty
    capped = "\n".join(internship_lines(with_jobs(listed(picks(20), qualified=52))))
    assert "The best 20 of 52 listings from the last 48 hours scored 60 or higher." in capped


def test_no_section_when_internships_were_not_searched():
    assert "## Internships" not in render_template(demo_data())


def test_listing_text_cannot_add_links_or_markup():
    nasty = job(company="[Evil](https://evil.example)", title="<b>Intern</b> `x` www.evil.example",
                url="https://example.com/a (b)", score=70, reason="See [this](http://x.example)",
                posted_at=TODAY)
    section = "\n".join(internship_lines(with_jobs(listed([nasty]))))
    assert "evil.example" not in section and "x.example" not in section
    assert "<b>" not in section and "`" not in section
    assert "[Apply](https://example.com/a%20%28b%29)" in section


def test_writer_brief_has_every_job_and_the_writer_never_sees_them():
    found = picks(3)
    data = with_jobs(listed(found))
    fake = FakeLLM("A short day.\n\n## Due soon\n")
    written = write_brief(data, fake)
    assert written.by == "claude"
    for j in found:
        assert j.company in written.text and j.url in written.text
    assert "Company 0" not in fake.calls[0]["prompt"] and "http" not in fake.calls[0]["prompt"]
    assert written.text.index("## Also due") < written.text.index("## Internships")
    fallback = write_brief(data, FakeLLM(error=LLMError("down")))
    assert all(j.url in fallback.text for j in found)


# --- picking ------------------------------------------------------------------------------------

def test_a_company_name_variant_takes_one_place():
    found = [
        job("Acme Systems", "ML Engineer Intern", "Austin, TX +1", score=80),
        job("Acme", "ML Engineer Intern", "Austin, TX; San Jose, CA", score=92),
        job("Acme", "Data Engineer Intern", "Austin, TX; San Jose, CA", score=75),  # other role
        job("Acme Foods", "ML Engineer Intern", "Boston, MA", score=70),           # other place
        job("Acmeville", "ML Engineer Intern", "Austin, TX; San Jose, CA", score=65),
    ]
    merged = dedupe(found)
    assert len(merged) == 5  # kept apart in the list itself
    assert [(j.company, j.score) for j in select_daily(merged, 60)] == [
        ("Acme", 92), ("Acme", 75), ("Acme Foods", 70), ("Acmeville", 65)]


def test_a_bare_united_states_beside_remote_is_the_same_place():
    assert len(dedupe([job(location="Remote; United States"), job(location="Remote")])) == 1


# --- the morning run ----------------------------------------------------------------------------

def test_demo_morning_lists_the_selected_jobs(tmp_path):
    store = Store(":memory:")
    path = morning([DemoSource()], store, CONFIG, NOW, brief_dir=tmp_path, jobs=search())
    section = path.read_text().split("## Internships", 1)[1]
    assert section.count("[Apply](") == 12 and "fewer than" not in section
    for company in ("Example Robotics", "Mock Payments", "Specimen Bank"):
        assert company in section
    assert "Firmware Intern" in section  # a weak match, above the minimum of 30
    for left_out in ("Marketing Intern", "Toronto", "Machine Learning Intern"):
        assert left_out not in section
    assert "_US citizenship required_" in section and "_advanced degree required_" in section
    assert runs(store) == [("ok", "")]


@pytest.mark.parametrize("source", [Lists(error="HTTP 404"), Broken()])
def test_a_failing_job_source_still_produces_a_brief(tmp_path, source):
    store = Store(":memory:")
    path = morning([DemoSource()], store, CONFIG, NOW, brief_dir=tmp_path, jobs=search(source))
    text = path.read_text()
    assert "Problem Set 7" in text and "## Internships" in text
    assert "> **Source failed:** github (" in text
    [(status, errors)] = runs(store)
    assert status == "partial" and "github (" in errors


def test_a_crash_in_the_internship_step_still_produces_a_brief(tmp_path):
    def explode(boards):
        raise RuntimeError("boom")

    store = Store(":memory:")
    broken = JobSearch(demo_github_source(), explode, PROFILE, DemoLLM())
    text = morning([DemoSource()], store, CONFIG, NOW, brief_dir=tmp_path, jobs=broken).read_text()
    assert "Problem Set 7" in text and "## Internships" not in text
    assert "> **Source failed:** internships (RuntimeError: boom)" in text
    assert runs(store) == [("partial", "internships (RuntimeError: boom)")]


def test_scoring_failure_is_noted_and_saved_scores_are_still_used(tmp_path):
    store = Store(":memory:")
    find_internships(search(), store, CONFIG, NOW)
    down = FakeLLM(error=LLMError("down"))
    found, errors = find_internships(search(llm=down), store, CONFIG, NOW)
    assert len(found.picks) == 12 and not errors and down.calls == []  # nothing left to judge

    fresh = Store(":memory:")
    path = morning([DemoSource()], fresh, CONFIG, NOW, brief_dir=tmp_path,
                   jobs=search(llm=FakeLLM(error=LLMError("down"))))
    assert "Scoring problem: Claude call failed (down)." in path.read_text()
    [(status, errors)] = runs(fresh)
    assert status == "partial" and "scout (Claude call failed (down))" in errors


def test_without_claude_only_saved_scores_are_listed():
    store = Store(":memory:")
    none = JobSearch(demo_github_source(), demo_ats_source, PROFILE, None)
    found, _ = find_internships(none, store, CONFIG, NOW)
    assert found.picks == [] and found.unscored == 14


def test_a_listing_gone_from_the_lists_is_not_picked_unless_a_list_failed():
    gone = job("Closed Co", url="https://example.com/closed", score=99, reason="Great.",
               posted_at=TODAY)
    store = Store(":memory:")
    store.upsert_job(gone, NOW - timedelta(days=1))
    found, _ = find_internships(search(), store, CONFIG, NOW)
    assert "Closed Co" not in [j.company for j in found.picks]
    found, errors = find_internships(search(Lists(error="HTTP 500")), store, CONFIG, NOW)
    assert "Closed Co" in [j.company for j in found.picks] and errors


def test_one_failed_list_is_noted():
    class Partly(Lists):
        class Stats:
            repo, error = "demo/other", "HTTP 404"

        last_stats = [Stats()]

    found, errors = find_internships(search(Partly()), Store(":memory:"), CONFIG, NOW)
    assert errors == ["github list demo/other (HTTP 404)"]


# --- the command --------------------------------------------------------------------------------

def test_brief_demo_shows_internships_with_no_account(tmp_path, monkeypatch, capsys):
    for name in ("config.yaml", "profile.example.yaml"):
        (tmp_path / name).write_text((REPO / name).read_text())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(requests, "Session", lambda: pytest.fail("demo opened a web session"))
    assert cli.main(["brief", "--demo", "--no-llm"]) == 0
    out = capsys.readouterr().out
    assert "## Internships" in out and out.count("[Apply](") == 12


def test_brief_without_a_usable_profile_says_what_to_do(tmp_path, monkeypatch, capsys):
    (tmp_path / "config.yaml").write_text((REPO / "config.yaml").read_text())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(requests, "Session", lambda: pytest.fail("no profile, so no job search"))
    for var in ("CANVAS_BASE_URL", "CANVAS_TOKEN", "GOOGLE_CLIENT_FILE", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    assert cli.main(["brief", "--no-llm"]) == 0
    assert "internships not configured (copy profile.example.yaml" in capsys.readouterr().out
    (tmp_path / "profile.yaml").write_text("roles: [secretrole]\n")
    assert cli.main(["brief", "--no-llm"]) == 0
    out = capsys.readouterr().out
    assert "profile.yaml is invalid" in out and "secretrole" not in out

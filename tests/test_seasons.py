"""The season switch (4.9): which stretch applies on a day, the notice before it changes, and
new-grad listings once the search asks for them."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from compass import cli, views
from compass.agents.scout import prompt_for, score_system
from compass.config import Profile, load_config
from compass.connectors.demo import DemoSource
from compass.connectors.jobs_ats import AtsJobsSource
from compass.connectors.jobs_github import GitHubJobsSource
from compass.demo import DEMO_TODAY, DEMO_TZ
from compass.engine.jobs import (
    dedupe, filter_jobs, names_other_season, rejection, title_kind, without_name_variants,
)
from compass.models import Job, JobBoard
from compass.orchestrator import brief_data, refresh
from compass.outputs.brief import render_template
from compass.store import Store

from .test_jobs_ats import Response as AtsResponse, Session as AtsSession
from .test_jobs_github import Session as ListSession, ok

REPO = Path(__file__).resolve().parent.parent
CONFIG = load_config(REPO / "config.yaml")
BASE = yaml.safe_load((REPO / "profile.example.yaml").read_text())


def profile(**changes) -> Profile:
    data = {k: v for k, v in BASE.items() if k not in ("season", "season_until")}
    data["seasons"] = [{"name": "Summer 2027", "until": date(2027, 6, 30)},
                       {"name": "any", "kinds": ["internship", "new_grad"]}]
    return Profile.model_validate(data | changes)


def job(title="Software Engineer Intern", flags=(), n=1, company="Acme", days=0, **more) -> Job:
    now = datetime(2027, 7, 2, 12, tzinfo=DEMO_TZ)
    return Job(id=f"job:github:{n}", source="github", company=company, title=title,
               location="Austin, TX", url=f"https://example.com/{n}", flags=list(flags),
               posted_at=now - timedelta(days=days, hours=1), **more)


AFTER = datetime(2027, 7, 2, 12, tzinfo=DEMO_TZ)


# --- which stretch applies -----------------------------------------------------------------------

def test_the_season_changes_the_day_after_it_ends():
    p = profile()
    assert (p.on(date(2027, 6, 30)).season, p.on(date(2027, 6, 30)).kinds) == (
        "Summer 2027", ["internship"])
    after = p.on(date(2027, 7, 1))
    assert (after.season, after.kinds) == ("any", ["internship", "new_grad"])


def test_the_old_two_line_form_still_works():
    p = Profile.model_validate(BASE)
    assert p.season == "Summer 2027" and p.kinds == ["internship"]
    assert p.on(date(2030, 1, 1)).season == "Summer 2027"  # the only stretch there is
    assert p.switch_notice(date(2027, 4, 29)) == ""


@pytest.mark.parametrize("changes", [
    {"season": "Summer 2027", "season_until": date(2027, 4, 30)},        # both ways at once
    {"seasons": [{"name": "Summer 2027"}, {"name": "any"}]},             # no end in the middle
    {"seasons": [{"name": "Summer 2027", "until": date(2027, 6, 1)},
                 {"name": "any", "until": date(2027, 5, 1)}]},           # out of order
    {"seasons": [{"name": "next year"}]},
    {"seasons": [{"name": "any", "kinds": ["part_time"]}]},
    {"seasons": [{"name": "any", "kinds": []}]},
])
def test_bad_seasons_are_refused(changes):
    with pytest.raises(ValidationError):
        profile(**changes)


def test_a_profile_needs_a_season_somehow():
    with pytest.raises(ValidationError):
        Profile.model_validate({k: v for k, v in BASE.items()
                                if k not in ("season", "season_until")})


# --- the notice ----------------------------------------------------------------------------------

@pytest.mark.parametrize("day, shown", [
    (date(2027, 6, 23), False), (date(2027, 6, 24), True), (date(2027, 6, 30), True),
    (date(2027, 7, 1), False),
])
def test_the_notice_appears_in_the_seven_days_before_the_switch(day, shown):
    assert bool(profile().switch_notice(day)) is shown


def test_the_notice_says_what_changes_and_is_in_the_brief():
    note = profile().switch_notice(date(2027, 6, 24))
    assert note == ("On July 1 the job search switches from Summer 2027 internships to "
                    "internships for any upcoming season and new-grad full-time roles.")
    r = refresh([DemoSource()], Store(":memory:"), CONFIG, DEMO_TODAY)
    text = render_template(brief_data(r, CONFIG, DEMO_TODAY, notice=note))
    assert f"> **Heads up:** {note}" in text


# --- what is kept --------------------------------------------------------------------------------

def test_new_grad_roles_are_left_out_before_the_switch_and_kept_after():
    role = job("Software Engineer", flags=["new_grad"])
    before = datetime(2027, 6, 30, 12, tzinfo=DEMO_TZ)
    assert rejection(role.model_copy(update={"posted_at": before - timedelta(hours=1)}),
                     profile(), before) == "kind"
    assert rejection(role, profile(), AFTER) is None


def test_after_the_switch_any_upcoming_internship_counts_but_not_a_past_one():
    kept = filter_jobs([job("Intern, Fall 2027", n=1), job("Intern, Summer 2028", n=2),
                        job("Intern 2026", n=3), job("Intern", n=4)], profile(), AFTER)
    assert sorted(j.id[-1] for j in kept) == ["1", "2", "4"]
    assert names_other_season("Intern 2026", "any", 2027)
    assert not names_other_season("Intern 2028", "any", 2027)


def test_a_new_grad_role_is_never_dropped_for_its_season():
    assert rejection(job("Engineer, Class of 2027", flags=["new_grad"]), profile(), AFTER) is None


def test_an_internship_and_a_new_grad_role_with_one_title_stay_two_listings():
    both = dedupe([job("Software Engineer Intern", n=1),
                   job("Software Engineer", flags=["new_grad"], n=2)])
    assert len(both) == 2
    assert len(without_name_variants(both)) == 2
    assert len(dedupe([job("Software Engineer", flags=["new_grad"], n=1),
                       job("Software Engineer", flags=["new_grad"], n=2)])) == 1


@pytest.mark.parametrize("title, kind", [
    ("Software Engineer Intern", "internship"), ("New Grad Software Engineer", "new_grad"),
    ("Software Engineer, University Graduate", "new_grad"), ("Early Career Developer", "new_grad"),
    ("Entry-Level Data Analyst", "new_grad"), ("Graduate Software Engineer", "new_grad"),
    ("New Graduate Internship", "internship"), ("Senior Software Engineer", None),
    ("Internal Tools Engineer", None), ("Graduate Research Assistant", None),
])
def test_what_a_title_says(title, kind):
    assert title_kind(title) == kind


# --- sources -------------------------------------------------------------------------------------

def test_listings_from_a_new_grad_list_are_marked():
    session = ListSession({"a/interns": ok("html.md"), "b/grads": ok("markdown.md")})
    source = GitHubJobsSource(["a/interns"], DEMO_TZ, DEMO_TODAY, session=session,
                              sleep=lambda _: None, new_grad_repos=["b/grads"])
    found = source.fetch(DEMO_TODAY, DEMO_TODAY).jobs
    assert len(session.calls) == 2 and any("new_grad" in j.flags for j in found)
    assert any("new_grad" not in j.flags for j in found)


POSTINGS = {"jobs": [
    {"id": 1, "title": "Software Engineer Intern", "absolute_url": "https://boards.greenhouse.io/a/jobs/1"},
    {"id": 2, "title": "New Grad Software Engineer", "absolute_url": "https://boards.greenhouse.io/a/jobs/2"},
    {"id": 3, "title": "Staff Engineer", "absolute_url": "https://boards.greenhouse.io/a/jobs/3"}]}


@pytest.mark.parametrize("kinds, ids", [
    (["internship"], {"1"}), (["internship", "new_grad"], {"1", "2"}), (["new_grad"], {"2"}),
])
def test_company_boards_keep_the_kinds_wanted(kinds, ids):
    source = AtsJobsSource([JobBoard(provider="greenhouse", board="a")], DEMO_TZ,
                           session=AtsSession({"/a/": AtsResponse(200, POSTINGS)}),
                           sleep=lambda _: None, kinds=kinds)
    found = source.fetch(DEMO_TODAY, DEMO_TODAY).jobs
    assert {j.id.rsplit(":", 1)[1] for j in found} == ids
    assert all(("new_grad" in j.flags) == (j.id.endswith("2")) for j in found)


@pytest.mark.parametrize("kinds, internship, grads", [
    (["internship"], True, False), (["internship", "new_grad"], True, True),
    (["new_grad"], False, True),
])
def test_only_the_lists_for_the_kinds_wanted_are_read(kinds, internship, grads):
    github, _ = cli._job_sources(CONFIG, DEMO_TODAY, False, kinds)
    repos = set(github._repos)
    assert bool(repos & set(CONFIG.jobs.github_repos)) is internship
    assert bool(repos & set(CONFIG.jobs.new_grad_repos)) is grads


# --- Claude and the chat hunt --------------------------------------------------------------------

def test_claude_is_told_which_listings_are_new_grad_and_what_is_wanted():
    listings = json.loads(prompt_for([job(), job("Engineer", flags=["new_grad"], n=2)]))["listings"]
    assert "type" not in listings[0] and listings[1]["type"] == "new-grad full-time"
    assert "flags" not in listings[1]
    assert '"kinds": ["internship", "new_grad"]' in score_system(profile().on(date(2027, 7, 2)))
    assert "2029-05" not in score_system(profile())


def test_the_chat_hunt_says_what_to_look_for_now():
    hunt = views.job_hunt(Store(":memory:"), profile(), CONFIG, AFTER)
    assert hunt.season == "any" and "new-grad full-time roles" in hunt.looking_for
    assert "SimplifyJobs/New-Grad-Positions" in hunt.github_lists
    before = views.job_hunt(Store(":memory:"), profile(), CONFIG, DEMO_TODAY)
    assert before.looking_for == "Summer 2027 internships"
    assert "SimplifyJobs/New-Grad-Positions" not in before.github_lists

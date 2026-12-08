"""The job tracker (4.8): events, follow-ups, the commands, brief, dashboard, chat tool and sync."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from compass import cli, views
from compass.agents.writer import write_brief
from compass.config import load_config
from compass.connectors.demo import DemoSource
from compass.demo import DEMO_JOB, DEMO_TODAY, demo_applications
from compass.engine.applications import fold, refusal, view
from compass.models import ApplicationEvent
from compass.orchestrator import brief_data, find_tailored, refresh, track_application
from compass.outputs import dashboard
from compass.outputs.brief import render_template
from compass.store import USER_TABLES, Store

from .test_mcp import data as ask, server_at
from .test_writer import FakeLLM

REPO = Path(__file__).resolve().parent.parent
CONFIG = load_config(REPO / "config.yaml")
NOW = DEMO_TODAY
TODAY = NOW.date()                  # Mon 2026-11-30
APPLIED = date(2026, 11, 20)


def event(status="applied", day=APPLIED, job="job:github:1", **more) -> ApplicationEvent:
    return ApplicationEvent(job_id=job, company="Acme", title="Data Intern",
                            url="https://example.com/1", status=status, happened_on=day, **more)


def store_with(*events) -> Store:
    store = Store(":memory:")
    for i, e in enumerate(events):
        store.add_application_event(e, NOW + timedelta(seconds=i))
    return store


# --- follow-ups ----------------------------------------------------------------------------------

@pytest.mark.parametrize("days, due", [(9, 0), (10, 1), (11, 1)])
def test_the_follow_up_reminder_appears_on_day_10_not_day_9(days, due):
    found = view([event()], APPLIED + timedelta(days=days))
    assert len(found.follow_ups) == due


def test_a_status_change_stops_the_automatic_reminder():
    later = APPLIED + timedelta(days=30)
    for status in ("interview", "offer", "rejected", "withdrawn"):
        assert view([event(), event(status, APPLIED + timedelta(days=2))], later).follow_ups == []


def test_a_follow_up_date_you_set_replaces_the_rule():
    own = [event(), event("applied", APPLIED + timedelta(days=1), follow_up_on=date(2027, 1, 5))]
    assert view(own, date(2027, 1, 4)).follow_ups == []
    assert [a.company for a in view(own, date(2027, 1, 5)).follow_ups] == ["Acme"]
    interview = [event(), event("interview", APPLIED, follow_up_on=APPLIED + timedelta(days=3))]
    assert view(interview, APPLIED + timedelta(days=3)).follow_ups


def test_closed_applications_never_need_a_follow_up_even_with_a_date():
    rows = [event("rejected", follow_up_on=APPLIED)]
    assert view(rows, TODAY).follow_ups == []


def test_this_week_is_today_and_the_six_days_before():
    rows = [event(day=TODAY - timedelta(days=6), job="a"),
            event(day=TODAY - timedelta(days=7), job="b"), event("saved", TODAY, job="c")]
    assert view(rows, TODAY).applied_this_week == 1


# --- history -------------------------------------------------------------------------------------

def test_status_changes_are_recorded_with_dates_and_nothing_is_edited():
    store = store_with(event("saved", date(2026, 11, 1)), event(),
                       event("interview", date(2026, 11, 25), note="Phone screen"))
    rows = store.get_application_events()
    assert [(e.status, e.happened_on) for e in rows] == [
        ("saved", date(2026, 11, 1)), ("applied", APPLIED), ("interview", date(2026, 11, 25))]
    assert all(e.id and e.created_at for e in rows)
    app, = fold(rows)
    assert (app.status, app.applied_on, app.updated_on) == ("interview", APPLIED,
                                                            date(2026, 11, 25))
    assert app.note == "Phone screen" and app.events == 3


def test_events_are_ordered_by_when_they_happened_not_when_they_were_typed():
    store = store_with(event("interview", date(2026, 11, 25)), event())  # back-dated apply
    assert fold(store.get_application_events())[0].status == "interview"


def test_an_unknown_status_is_never_stored():
    with pytest.raises(ValueError):
        event("ghosted")


def test_sync_carries_applications():
    assert "application_events" in USER_TABLES


@pytest.mark.parametrize("current, new, via, ok", [
    (None, "saved", "save", True), ("saved", "saved", "save", False),
    ("applied", "saved", "status", False), ("saved", "applied", "apply", True),
    ("applied", "applied", "apply", False), ("interview", "applied", "apply", False),
    ("rejected", "applied", "apply", True), ("applied", "applied", "status", True),
])
def test_which_steps_are_allowed(current, new, via, ok):
    assert (refusal(current, new, via) is None) is ok


# --- recording -----------------------------------------------------------------------------------

@pytest.fixture
def tracked(tmp_path):
    """A store with one saved listing and a folder with tailored PDFs for its company."""
    store = Store(":memory:")
    store.upsert_job(DEMO_JOB, NOW)
    out = tmp_path / "tailored"
    out.mkdir()
    for name in ("resume_samplesystems.pdf", "cover_letter_samplesystems.pdf",
                 "resume_samplesystemsx.pdf", "other.pdf"):
        (out / name).write_bytes(b"%PDF")
    return store, tmp_path


def track(store, ref=DEMO_JOB.id, status="applied", via="apply", **kw):
    return track_application(store, ref, status, NOW, TODAY, via=via, **kw)


def test_applying_records_the_job_and_picks_up_that_companys_pdfs(tracked):
    store, folder = tracked
    app = track(store, folder=folder)
    assert (app.company, app.status, app.applied_on) == ("Sample Systems", "applied", TODAY)
    assert (app.resume_file, app.cover_file) == ("resume_samplesystems.pdf",
                                                 "cover_letter_samplesystems.pdf")
    assert app.follow_up_on == TODAY + timedelta(days=10)


def test_a_job_can_be_named_by_its_link(tracked):
    assert track(tracked[0], ref=DEMO_JOB.url).job_id == DEMO_JOB.id


def test_the_newest_copy_for_a_company_is_the_one(tracked):
    store, folder = tracked
    second = folder / "tailored" / "resume_samplesystems_2.pdf"
    second.write_bytes(b"%PDF")
    import os
    os.utime(second, (2_000_000_000, 2_000_000_000))
    assert find_tailored(folder, DEMO_JOB)[0] == "resume_samplesystems_2.pdf"


def test_a_tracked_job_is_still_found_after_the_listing_is_gone(tracked):
    store, _ = tracked
    track(store)
    store.db.execute("DELETE FROM jobs")
    app = track(store, status="interview", via="status")
    assert (app.company, app.status) == ("Sample Systems", "interview")


@pytest.mark.parametrize("kw, why", [
    ({"happened_on": TODAY + timedelta(days=1)}, "in the future"),
    ({"follow_up_on": TODAY - timedelta(days=1)}, "before"),
    ({"resume_file": "../main.tex"}, "No resume file"),
    ({"resume_file": "nope.pdf"}, "No resume file"),
    ({"cover_file": "nope.pdf"}, "No cover letter file"),
])
def test_bad_input_records_nothing(tracked, kw, why):
    store, folder = tracked
    with pytest.raises(ValueError, match=why):
        track(store, folder=folder, **kw)
    assert store.get_application_events() == []


def test_an_unknown_job_records_nothing():
    store = Store(":memory:")
    with pytest.raises(KeyError, match="No saved listing"):
        track(store, ref="job:github:none")
    assert store.get_application_events() == []


# --- brief, dashboard and chat -------------------------------------------------------------------

def demo_store() -> Store:
    store = store_with(*demo_applications())
    refresh([DemoSource()], store, CONFIG, NOW)
    return store


def demo_brief():
    store = demo_store()
    r = refresh([DemoSource()], store, CONFIG, NOW)
    return brief_data(r, CONFIG, NOW, applications=views.applications(store, CONFIG, NOW))


def test_the_brief_has_the_applications_line_and_the_follow_up():
    text = render_template(demo_brief())
    assert "## Applications" in text and "1 applied this week. 1 follow-up due." in text
    assert "Northwind Labs" in text and "(12 days ago)" in text


def test_code_writes_that_section_for_claudes_brief_too():
    data = demo_brief()
    reply = "Busy day.\n\n## Due soon\n\n" + "\n".join(f"- {t.title}" for t in data.due)
    llm = FakeLLM(reply)
    written = write_brief(data, llm)
    assert written.by == "claude" and "## Applications" in written.text
    assert "Northwind" not in str(llm.__dict__)  # never sent to Claude


def test_no_applications_means_no_section():
    store = Store(":memory:")
    r = refresh([DemoSource()], store, CONFIG, NOW)
    data = brief_data(r, CONFIG, NOW, applications=views.applications(store, CONFIG, NOW))
    assert "## Applications" not in render_template(data)


def test_a_companys_markup_cannot_get_into_the_brief():
    store = store_with(ApplicationEvent(
        job_id="x", company="[Click](http://evil.example) **Co**", title="Intern",
        status="applied", happened_on=APPLIED))
    r = refresh([DemoSource()], store, CONFIG, NOW)
    text = render_template(brief_data(r, CONFIG, NOW,
                                      applications=views.applications(store, CONFIG, NOW)))
    assert "evil.example" not in text and "**Co**" not in text


def page(path, events=()) -> str:
    """The dashboard over a database holding `events` (it opens the store on its own thread)."""
    with Store(str(path)) as store:
        for e in events:
            store.add_application_event(e, NOW)
    app = dashboard.build_app(lambda: Store(str(path)), CONFIG, lambda: NOW)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        return client.get("/").text


def test_the_dashboard_lists_applications_by_stage(tmp_path):
    text = page(tmp_path / "d.db", demo_applications())
    assert 'id="applications"' in text and "follow up now" in text
    for company in ("Northwind Labs", "Contoso", "Fabrikam Robotics", "Tailspin"):
        assert company in text


def test_the_dashboard_escapes_and_links_only_web_addresses(tmp_path):
    text = page(tmp_path / "d.db", [ApplicationEvent(
        job_id="x", company="<script>", title="t", url="javascript:alert(1)", status="saved",
        happened_on=APPLIED)])
    assert "<script>" not in text and "javascript:" not in text


def test_an_empty_dashboard_says_how_to_start(tmp_path):
    assert "compass apply" in page(tmp_path / "d.db")


def test_the_chat_tool_lists_and_filters_applications():
    server = server_at(store=demo_store())
    out = ask(server, "get_applications")
    assert out["applied_this_week"] == 1 and len(out["applications"]) == 4
    assert out["follow_ups_due"][0]["company"] == "Northwind Labs"
    only = ask(server, "get_applications", status="interview")
    assert [a["status"] for a in only["applications"]] == ["interview"]


def test_the_chat_tool_refuses_a_made_up_status():
    from .test_mcp import call
    result = call(server_at(store=demo_store()), "get_applications", status="ghosted")
    assert result.is_error


# --- commands ------------------------------------------------------------------------------------

@pytest.fixture
def folder(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text((REPO / "config.yaml").read_text())
    (tmp_path / "profile.example.yaml").write_text((REPO / "profile.example.yaml").read_text())
    monkeypatch.chdir(tmp_path)
    with Store("compass.db") as store:
        store.upsert_job(DEMO_JOB, NOW)
    return tmp_path


def test_save_apply_status_and_list(folder, capsys):
    assert cli.main(["save", DEMO_JOB.id]) == 0
    assert cli.main(["apply", DEMO_JOB.id, "--note", "sent", "it"]) == 0
    assert cli.main(["status", DEMO_JOB.id, "interview", "--follow-up", "2099-01-01"]) == 0
    assert cli.main(["applications"]) == 0
    out = capsys.readouterr().out
    assert "Interview (1)" in out and "Sample Systems" in out and '"sent it"' in out
    assert "compass sync" in out
    with Store("compass.db") as store:
        assert [e.status for e in store.get_application_events()] == [
            "saved", "applied", "interview"]


def test_commands_explain_what_they_cant_do(folder, capsys):
    assert cli.main(["apply"]) == 1 and cli.main(["apply", "job:github:no"]) == 1
    assert cli.main(["apply", DEMO_JOB.id]) == 0
    assert cli.main(["apply", DEMO_JOB.id]) == 1
    err = capsys.readouterr().err
    assert "Usage" in err and "No saved listing" in err and "already applied" in err
    with pytest.raises(SystemExit):
        cli.main(["apply", DEMO_JOB.id, "--date", "tomorrow"])


def test_demo_commands_write_nothing(folder, capsys):
    for args in (["apply", "--demo"], ["save", "--demo"], ["applications", "--demo"],
                 ["status", "--demo", "job:demo:a2", "rejected"]):
        assert cli.main(args) == 0
    assert "Nothing kept (demo)" in capsys.readouterr().out
    with Store("compass.db") as store:
        assert store.get_application_events() == []


def test_an_empty_list_says_how_to_start(folder, capsys):
    assert cli.main(["applications"]) == 0
    assert "No applications tracked yet" in capsys.readouterr().out

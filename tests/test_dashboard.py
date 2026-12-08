"""The local dashboard (step 2.10). FastAPI's test client calls the app in-process: no network."""

import re
import socket
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from compass import cli
from compass.config import load_config, load_profile
from compass.connectors.demo import DemoSource, demo_ats_source, demo_github_source
from compass.demo import DEMO_TODAY, DEMO_TZ
from compass.agents.demo_llm import DemoLLM
from compass.models import Internships, Job, Task
from compass.orchestrator import JobSearch, morning
from compass.outputs import dashboard
from compass.store import MIGRATIONS, Store

REPO = Path(__file__).resolve().parents[1]
CONFIG = load_config(REPO / "config.yaml")
NOW = DEMO_TODAY
LOCAL = "http://127.0.0.1"


def client(open_store, now=NOW) -> TestClient:
    return TestClient(dashboard.build_app(open_store, CONFIG, lambda: now), base_url=LOCAL)


def demo_page(now=NOW) -> str:
    with client(lambda: cli._demo_store(CONFIG), now) as web:
        response = web.get("/")
    assert response.status_code == 200
    return response.text


def section(page: str, ident: str) -> str:
    return page.split(f'<section id="{ident}">', 1)[1].split("</section>", 1)[0]


@pytest.fixture(autouse=True)
def in_repo(monkeypatch):
    monkeypatch.chdir(REPO)  # the demo reads profile.example.yaml


# --- each section ---------------------------------------------------------------------------

def test_every_section_renders_with_demo_data():
    page = demo_page()
    today = section(page, "today")
    assert "Study: Problem Set 7" in today and "08:00–" in today and "Study time:" in today
    due = section(page, "due")
    assert "<h3>Overdue</h3>" in due and "<h3>Today, Mon Nov 30</h3>" in due
    assert "<h3>Tomorrow, Tue Dec 1</h3>" in due and "of work left" in due
    assert "Lab 6: Hash Tables" not in due  # submitted
    assert "Discussion Post: Week 13" in section(page, "warnings")
    jobs = section(page, "internships")
    assert '<span class="score">90</span><strong>Example Robotics</strong>' in jobs
    assert 'href="https://example.com/jobs/6"' in jobs
    assert "US citizenship required" in jobs and "Backend work" in jobs
    assert "<h3>Last 24 hours</h3>" in jobs and "<h3>24–48 hours</h3>" in jobs
    assert "Marketing Intern" not in jobs


def test_the_current_block_is_highlighted():
    page = demo_page(NOW.replace(hour=8, minute=10))
    [current] = re.findall(r'<li class="[a-z]+ now" aria-current="time">.*?</li>', page)
    assert "08:00–" in current and "now</span>" in current
    assert 'aria-current="time"' not in demo_page(NOW)  # 07:00, before the first block


def test_earlier_blocks_are_marked_past():
    page = demo_page(NOW.replace(hour=23, minute=59))
    assert " past" in section(page, "today") and 'aria-current="time"' not in page


def test_internships_match_the_brief(tmp_path):
    db = str(tmp_path / "compass.db")
    search = JobSearch(demo_github_source(), demo_ats_source,
                       load_profile(REPO / "profile.example.yaml"), DemoLLM())
    brief = morning([DemoSource()], Store(db), CONFIG, NOW, brief_dir=tmp_path,
                    jobs=search).read_text()
    with client(lambda: Store(db)) as web:
        page = web.get("/").text
    in_brief = re.findall(r"\[Apply\]\((\S+?)\)", brief)
    assert in_brief and re.findall(r'<a href="([^"]+)"', page) == in_brief


def test_an_empty_database_says_what_to_run():
    with client(lambda: Store(":memory:")) as web:
        page = web.get("/").text
    assert "No plan is saved for today. Run: compass brief" in section(page, "today")
    assert "Nothing due." in section(page, "due")
    assert "None." in section(page, "warnings")
    assert "No internship list is saved for today" in section(page, "internships")


def test_yesterdays_plan_and_list_are_not_shown_as_todays():
    page = demo_page(NOW + timedelta(days=1))
    assert "No plan is saved for today" in page
    assert "No internship list is saved for today" in page
    assert "Problem Set 7" in section(page, "due")  # tasks are still current


def test_a_new_save_shows_on_the_next_load(tmp_path):
    db = str(tmp_path / "compass.db")
    with client(lambda: Store(db)) as web:
        assert "Fresh Co" not in web.get("/").text
        Store(db).save_internships(NOW.date(), Internships(
            picks=[Job(id="job:github:1", company="Fresh Co", title="Intern", source="github",
                       score=80, posted_at=NOW)],
            qualified=1, min_score=30, wanted=10, selected_at=NOW))
        page = web.get("/").text
    assert "Fresh Co" in page and "fewer than 10" in page and "List made at 07:00." in page


# --- safety ---------------------------------------------------------------------------------

def test_outside_text_cannot_add_markup_or_script_links():
    def seeded() -> Store:
        store = Store(":memory:")
        store.upsert_task(Task(id="demo:1", title="<script>alert(1)</script>", source="demo",
                               course='"><b>', due=NOW + timedelta(days=1)), NOW)
        store.save_internships(NOW.date(), Internships(
            picks=[Job(id="job:github:1", company="<img src=x>", title="Intern", source="github",
                       location="</li>", reason="<iframe>", score=70, posted_at=NOW,
                       url="javascript:alert(1)", flags=["<u>"]),
                   Job(id="job:github:2", company="Quote Co", title="Intern", source="github",
                       score=60, posted_at=NOW, url='https://example.com/a"onmouseover="x')],
            qualified=2, min_score=30, wanted=10, notes=["<em>"], selected_at=NOW))
        return store

    with client(seeded) as web:
        response = web.get("/")
    page = response.text
    for raw in ("<script", "<img", "<iframe", "<b>", "<u>", "<em>", "javascript:", '"onmouseover'):
        assert raw not in page
    assert "&lt;script&gt;" in page and "Quote Co" in page
    assert "default-src 'none'" in response.headers["content-security-policy"]


def test_only_requests_addressed_to_this_machine_are_answered():
    with client(lambda: Store(":memory:")) as web:
        assert web.get("/", headers={"host": "localhost:8765"}).status_code == 200
        assert web.get("/", headers={"host": "attacker.example"}).status_code == 400


def test_the_page_is_the_only_route_and_nothing_can_be_posted():
    with client(lambda: Store(":memory:")) as web:
        assert web.post("/").status_code == 405
        for path in ("/docs", "/openapi.json", "/compass.db", "/.env"):
            assert web.get(path).status_code == 404


def test_loading_the_page_writes_nothing():
    stores = []

    def seeded() -> Store:
        store = cli._demo_store(CONFIG)
        stores.append((store, store.db.total_changes))
        return store

    with client(seeded) as web:
        web.get("/")
        web.get("/")
        store, before = stores[0]
        # The connection lives on the server's thread; the counter is safe to read from here.
        assert store.db.total_changes == before


# --- starting it ----------------------------------------------------------------------------

def test_the_server_binds_to_this_machine_only(monkeypatch):
    seen = {}
    monkeypatch.setattr(dashboard.uvicorn, "run", lambda app, **kw: seen.update(kw))
    dashboard.serve(dashboard.build_app(lambda: Store(":memory:"), CONFIG, lambda: NOW))
    assert seen["host"] == "127.0.0.1" and seen["port"] == 8765


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_command_prints_the_url_and_serves_demo_data(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli, "DB_PATH", str(tmp_path / "untouched.db"))
    served = {}
    monkeypatch.setattr(dashboard, "serve", lambda app, port: served.update(app=app, port=port))
    port = free_port()
    assert cli.main(["dashboard", "--demo", "--port", str(port)]) == 0
    assert f"http://127.0.0.1:{port}/" in capsys.readouterr().out and served["port"] == port
    with TestClient(served["app"], base_url=LOCAL) as web:
        assert "Problem Set 7" in web.get("/").text
    assert not (tmp_path / "untouched.db").exists()


def test_the_real_command_reads_the_saved_database(monkeypatch, tmp_path):
    db = str(tmp_path / "compass.db")
    Store(db).upsert_task(Task(id="demo:1", title="Saved Essay", source="demo",
                               due=datetime.now(DEMO_TZ) + timedelta(days=2)),
                          datetime.now(DEMO_TZ))
    monkeypatch.setattr(cli, "DB_PATH", db)
    monkeypatch.setattr(cli, "load_env", lambda *a, **k: pytest.fail("the dashboard read .env"))
    served = {}
    monkeypatch.setattr(dashboard, "serve", lambda app, port: served.update(app=app))
    assert cli.main(["dashboard", "--port", str(free_port())]) == 0
    with TestClient(served["app"], base_url=LOCAL) as web:
        assert "Saved Essay" in web.get("/").text


def test_a_port_in_use_is_explained(monkeypatch, capsys):
    monkeypatch.setattr(dashboard, "serve", lambda *a: pytest.fail("started anyway"))
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        assert cli.main(["dashboard", "--demo", "--port", str(port)]) == 1
    out, err = capsys.readouterr()
    assert "in use" in err and "http://" not in out


# --- saving the list ------------------------------------------------------------------------

def test_a_saved_list_reads_back_and_a_later_one_replaces_it(tmp_path):
    store = Store(str(tmp_path / "compass.db"))
    assert store.version == len(MIGRATIONS) and store.get_internships(NOW.date()) is None
    first = Internships(picks=[Job(id="job:github:1", company="A", title="Intern", source="github",
                                   score=70, posted_at=NOW, flags=["citizenship"])],
                        qualified=1, min_score=30, wanted=10, selected_at=NOW)
    store.save_internships(NOW.date(), first)
    assert store.get_internships(NOW.date()) == first
    store.save_internships(NOW.date(), first.model_copy(update={"picks": [], "qualified": 0}))
    assert store.get_internships(NOW.date()).picks == []
    with pytest.raises(ValueError):
        store.save_internships(NOW.date(), first.model_copy(
            update={"selected_at": datetime(2026, 11, 30, 7)}))


def test_a_database_from_before_this_step_gains_the_table(tmp_path):
    path = str(tmp_path / "old.db")
    store = Store(path)
    store.db.executescript(
        "DROP TABLE internship_lists; DROP TABLE job_finds; DROP TABLE application_events;"
        "PRAGMA user_version = 9;")
    store.db.close()
    assert Store(path).get_internships(NOW.date()) is None

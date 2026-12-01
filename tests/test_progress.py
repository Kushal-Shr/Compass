"""Progress logging (step 2.3): the store, the MCP tool, `compass log` and the planner."""

import asyncio
import json
import re
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from mcp import Client

from compass import cli
from compass.agents.writer import prompt_data
from compass.config import load_config
from compass.connectors.base import SourceResult
from compass.demo import DEMO_TODAY
from compass.mcp.server import build_server
from compass.models import Task
from compass.orchestrator import brief_data, refresh
from compass.outputs.brief import render_template
from compass.store import MIGRATIONS, SCHEMA, Store

REPO = Path(__file__).resolve().parent.parent
CONFIG = load_config(REPO / "config.yaml")


def essay(due_in_days: int = 4) -> Task:
    return Task(id="demo:1", title="Essay", source="demo", course="ENG 1",
                due=DEMO_TODAY + timedelta(days=due_in_days))


class OneTask:
    name = "demo"

    def __init__(self, task: Task):
        self.task = task

    def fetch(self, start, end):
        return SourceResult(source=self.name, tasks=[self.task])


def planned(minutes: int, due_in_days: int = 4) -> tuple[Store, OneTask]:
    store, source = Store(":memory:"), OneTask(essay(due_in_days))
    refresh([source], store, CONFIG, DEMO_TODAY)
    store.set_estimate("demo:1", minutes, DEMO_TODAY)
    return store, source


def study_minutes(store: Store, source: OneTask) -> int:
    plan = refresh([source], store, CONFIG, DEMO_TODAY).plan
    return sum(b.minutes for b in plan.blocks if b.task_id == "demo:1")


def log(store: Store, **args):
    server = build_server(store, CONFIG, lambda: DEMO_TODAY)

    async def run():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool("log_progress", args)

    return asyncio.run(run())


def rows(store: Store) -> list[tuple]:
    return [tuple(r) for r in store.db.execute(
        "SELECT task_id, minutes, note, source FROM progress ORDER BY rowid")]


# --- store --------------------------------------------------------------------------------------

def test_done_minutes_is_the_sum_of_rows_and_survives_a_refresh():
    store, source = planned(300)
    first = store.add_progress("demo:1", 40, "outline", "cli", DEMO_TODAY)
    second = store.add_progress("demo:1", 25, "", "mcp", DEMO_TODAY)
    assert first != second
    refresh([source], store, CONFIG, DEMO_TODAY)
    task = store.get_tasks()[0]
    assert (task.done_minutes, task.remaining_minutes) == (65, 235)


def test_remaining_never_goes_below_zero():
    store, _ = planned(60)
    store.add_progress("demo:1", 90, "", "cli", DEMO_TODAY)
    assert store.get_tasks()[0].remaining_minutes == 0


@pytest.mark.parametrize("minutes", [0, -5, 601])
def test_store_rejects_minutes_outside_1_to_600(minutes):
    store, _ = planned(60)
    with pytest.raises(ValueError):
        store.add_progress("demo:1", minutes, "", "cli", DEMO_TODAY)
    assert rows(store) == []


def test_store_accepts_the_limits_and_rejects_unknown_task_and_source():
    store, _ = planned(900)
    store.add_progress("demo:1", 1, "", "cli", DEMO_TODAY)
    store.add_progress("demo:1", 600, "", "cli", DEMO_TODAY)
    with pytest.raises(KeyError):
        store.add_progress("demo:nope", 10, "", "cli", DEMO_TODAY)
    with pytest.raises(ValueError):
        store.add_progress("demo:1", 10, "", "web", DEMO_TODAY)
    assert len(rows(store)) == 2


def test_version_4_database_gets_the_progress_table(tmp_path):
    path = tmp_path / "v4.db"
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for sql in MIGRATIONS[:4]:
        old.executescript(sql)
    old.execute("INSERT INTO tasks (id, title, source, course, points, est_minutes, done_minutes,"
                " submitted, url) VALUES ('demo:1','Essay','demo','',0,60,0,0,'')")
    old.execute("PRAGMA user_version = 4")
    old.commit()
    old.close()
    store = Store(str(path))
    assert store.version == len(MIGRATIONS)
    store.add_progress("demo:1", 15, "", "cli", DEMO_TODAY)
    assert store.get_tasks()[0].remaining_minutes == 45


# --- MCP tool -----------------------------------------------------------------------------------

def test_log_progress_updates_remaining_minutes():
    store, _ = planned(300)
    first = json.loads(log(store, task_id="demo:1", minutes=45, note="intro").content[0].text)
    assert first == {"task_id": "demo:1", "title": "Essay", "logged_now": 45,
                     "logged_minutes": 45, "est_minutes": 300, "remaining_minutes": 255}
    second = json.loads(log(store, task_id="demo:1", minutes=15).content[0].text)
    assert (second["logged_minutes"], second["remaining_minutes"]) == (60, 240)
    assert rows(store) == [("demo:1", 45, "intro", "mcp"), ("demo:1", 15, "", "mcp")]


@pytest.mark.parametrize("args, message", [
    ({"task_id": "demo:nope", "minutes": 30}, "Unknown task ID"),
    ({"task_id": "demo:1", "minutes": 0}, "from 1 to 600"),
    ({"task_id": "demo:1", "minutes": 601}, "from 1 to 600"),
])
def test_log_progress_rejects_bad_input(args, message):
    store, _ = planned(300)
    result = log(store, **args)
    assert result.is_error
    assert message in result.content[0].text and "Nothing was logged" in result.content[0].text
    assert rows(store) == []


def test_log_progress_only_adds_a_progress_row():
    """D7: a log_* tool appends to a user table and touches nothing else."""
    store, _ = planned(300)

    def everything_else() -> list[str]:
        return [line for line in store.db.iterdump() if '"progress"' not in line]

    before, changes = everything_else(), store.db.total_changes
    log(store, task_id="demo:1", minutes=30)
    assert store.db.total_changes == changes + 1
    assert everything_else() == before


# --- planner and outputs ------------------------------------------------------------------------

def test_planner_gives_less_time_after_progress_is_logged():
    store, source = planned(600)
    before = study_minutes(store, source)
    log(store, task_id="demo:1", minutes=240)
    after = study_minutes(store, source)
    assert 0 < after < before


def test_a_fully_logged_task_gets_no_time_and_says_why():
    store, source = planned(60, due_in_days=1)
    log(store, task_id="demo:1", minutes=60)
    assert study_minutes(store, source) == 0
    data = brief_data(refresh([source], store, CONFIG, DEMO_TODAY), CONFIG, DEMO_TODAY)
    text = render_template(data)
    assert "1 h logged, none left on the estimate" in text
    assert "no time estimated" not in text
    assert prompt_data(data)["due"][0]["work_left"] == "none left on the estimate"


# --- command line -------------------------------------------------------------------------------

@pytest.fixture
def in_repo(monkeypatch):
    monkeypatch.chdir(REPO)


def test_compass_log_demo(in_repo, capsys):
    assert cli.main(["log", "demo:110", "45", "sketched", "the", "design", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "Logged 45 min on demo:110 (demo database, not saved). 45 of " in out


@pytest.mark.parametrize("args, message", [
    (["demo:999", "30"], "unknown task demo:999"),
    (["demo:110", "0"], "from 1 to 600"),
])
def test_compass_log_rejects_bad_input(in_repo, capsys, args, message):
    assert cli.main(["log", *args, "--demo"]) == 1
    assert message in capsys.readouterr().err


def test_logged_time_shows_in_compass_tasks(tmp_path, monkeypatch, capsys):
    """Real mode with no sources configured: `log` writes compass.db and `tasks` shows it."""
    (tmp_path / "config.yaml").write_text((REPO / "config.yaml").read_text())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "load_env", lambda: None)
    monkeypatch.setattr(cli, "build_sources", lambda config, secrets: ([], []))
    monkeypatch.setattr(cli, "_share", lambda config: True)  # sharing is tested in test_sync.py
    store = Store("compass.db")
    store.upsert_task(essay(), DEMO_TODAY)
    store.set_estimate("demo:1", 120, DEMO_TODAY)
    assert cli.main(["log", "demo:1", "50"]) == 0
    capsys.readouterr()
    assert cli.main(["tasks"]) == 0
    out = capsys.readouterr().out
    assert "Done" in out and "Left" in out
    assert re.search(r"demo:1 .* 120m +50m +70m", out)


# --- Project instructions -----------------------------------------------------------------------

def test_instructions_template_names_real_tools_and_has_the_placeholder():
    text = (REPO / "projects" / "subject-instructions.md").read_text()
    assert "{COURSE}" in text
    server = build_server(Store(":memory:"), CONFIG, lambda: DEMO_TODAY)
    tools = {t.name for t in asyncio.run(server.list_tools())}
    for name in ("get_today_plan", "get_upcoming", "log_progress"):
        assert name in text and name in tools

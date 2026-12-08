import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from mcp import Client, StdioServerParameters, stdio_client

from compass.config import load_config
from compass.connectors.base import SourceResult
from compass.connectors.demo import DemoSource
from compass.demo import BIO, CS, DEMO_TODAY, HIST, MATH
from compass.mcp.server import build_server
from compass.models import Event, Task
from compass.orchestrator import refresh
from compass.store import Store

NOW = datetime(2026, 11, 30, 7, 5, tzinfo=ZoneInfo("America/Chicago"))
EXPECTED = "Compass is connected. Local time: Mon 2026-11-30 07:05 CST"
REPO = Path(__file__).resolve().parent.parent
CONFIG = load_config(REPO / "config.yaml")
READ_TOOLS = ["ping", "get_today_plan", "get_upcoming", "list_courses", "get_applications"]
TOOLS = [*READ_TOOLS, "get_application_kit", "log_application", "log_progress", "get_job_hunt",
         "log_job"]


def demo_store() -> Store:
    store = Store(":memory:")
    refresh([DemoSource()], store, CONFIG, DEMO_TODAY)
    return store


def server_at(now: datetime = DEMO_TODAY, store: Store | None = None):
    return build_server(store or demo_store(), CONFIG, lambda: now)


def call(server, tool: str, **args):
    return ask(server, lambda c: c.call_tool(tool, args))


def data(server, tool: str, **args) -> dict:
    result = call(server, tool, **args)
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def parse(written: str) -> datetime:
    """Reads "Mon Dec 7, 2:00 PM" back. The demo is all in late 2026."""
    return datetime.strptime(f"2026 {written}", "%Y %a %b %d, %I:%M %p").replace(
        tzinfo=CONFIG.tz)


def ask(server, request):
    async def run():
        async with Client(server, raise_exceptions=True) as client:
            return await request(client)

    return asyncio.run(run())


def test_server_is_named_compass_and_lists_its_tools():
    server = server_at()
    tools = ask(server, lambda c: c.list_tools()).tools
    assert server.name == "compass"
    assert [t.name for t in tools] == TOOLS
    assert all(t.description for t in tools)


def test_ping_returns_the_message_and_local_time():
    result = call(server_at(NOW), "ping")
    assert not result.is_error
    assert result.content[0].text == EXPECTED


def test_ping_reads_the_clock_on_every_call():
    times = iter([NOW, NOW.replace(hour=8)])
    server = build_server(Store(":memory:"), CONFIG, lambda: next(times))

    async def twice(client):
        return [(await client.call_tool("ping", {})).content[0].text for _ in range(2)]

    first, second = ask(server, twice)
    assert "07:05" in first and "08:05" in second


def test_compass_mcp_serves_stdio_from_another_folder(tmp_path):
    """The way Claude Desktop starts it: a subprocess whose working directory isn't the repo.
    Local pipes only, no network."""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "compass.cli", "mcp", "--demo", "--dir", str(REPO)],
        cwd=str(tmp_path),
    )
    result = ask(stdio_client(params), lambda c: c.call_tool("ping", {}))
    assert result.content[0].text == "Compass is connected. Local time: Mon 2026-11-30 07:00 CST"


def test_mcp_command_rejects_a_missing_folder(tmp_path, capsys):
    from compass.cli import main

    assert main(["mcp", "--dir", str(tmp_path / "nope")]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""  # stdout belongs to the protocol
    assert "not a folder" in captured.err


def test_mcp_command_needs_config_yaml(tmp_path, monkeypatch, capsys):
    from compass.cli import main

    monkeypatch.chdir(tmp_path)  # restores the working directory that --dir changes
    assert main(["mcp", "--dir", str(tmp_path)]) == 1
    assert "config.yaml not found" in capsys.readouterr().err


# --- plan tools (step 2.2) ---------------------------------------------------------------------

def test_get_today_plan_returns_the_saved_blocks_in_time_order():
    store = demo_store()
    saved = store.get_plan(DEMO_TODAY.date())
    out = data(server_at(store=store), "get_today_plan")
    assert out["date"] == "Mon Nov 30"
    assert [(parse(b["start"]), parse(b["end"]), b["kind"], b["title"], b.get("task_id"))
            for b in out["blocks"]] == [
        (b.start, b.end, b.kind, b.title, b.task_id) for b in saved.blocks]
    starts = [parse(b["start"]) for b in out["blocks"]]
    assert starts == sorted(starts) and starts
    study = next(b for b in out["blocks"] if b["kind"] == "study")
    assert study["course"] and study["task_id"].startswith("demo:")


def test_times_are_written_out_in_local_time():
    first = data(server_at(), "get_today_plan")["blocks"][0]
    assert first["start"].startswith("Mon Nov 30, ")
    assert first["start"].endswith(("AM", "PM"))


def test_course_filter_drops_other_courses_study_blocks():
    server = server_at()
    everything = data(server, "get_today_plan")["blocks"]
    study = [b for b in everything if b["kind"] == "study"]
    assert len({b["course"] for b in study}) > 1  # or the filter proves nothing
    for course in {b["course"] for b in study}:
        out = data(server, "get_today_plan", course=course)
        assert out["course"] == course
        assert out["blocks"] == [b for b in study if b["course"] == course]
        assert out["other_study_blocks"] == len(study) - len(out["blocks"])


def test_course_name_ignores_case_and_an_unknown_one_lists_the_known():
    server = server_at()
    assert data(server, "get_today_plan", course=f"  {MATH.lower()} ")["course"] == MATH
    for tool in ("get_today_plan", "get_upcoming"):
        result = call(server, tool, course="CHEM 999")
        assert result.is_error
        assert "CHEM 999" in result.content[0].text and CS in result.content[0].text


def test_no_saved_plan_says_to_run_brief():
    store = demo_store()
    out = data(server_at(DEMO_TODAY + timedelta(days=1), store), "get_today_plan")
    assert out["date"] == "Tue Dec 1"
    assert "compass brief" in out["message"] and "blocks" not in out


def test_unplaced_tasks_are_reported_for_their_course_only():
    store = demo_store()
    plan = store.get_plan(DEMO_TODAY.date())
    store.save_plan(plan.model_copy(update={"unplaced": ["demo:110"]}))
    server = server_at(store=store)
    assert [t["task_id"] for t in data(server, "get_today_plan")["didnt_fit_today"]] == ["demo:110"]
    assert "didnt_fit_today" in data(server, "get_today_plan", course=CS)
    assert "didnt_fit_today" not in data(server, "get_today_plan", course=BIO)


def test_get_upcoming_only_returns_tasks_due_within_the_days():
    out = data(server_at(), "get_upcoming", days=3)
    ids = [t["task_id"] for t in out["tasks"]]
    # 101 tonight, 102 overdue, 104 tomorrow. 103 is submitted. 105 is due just past 3 days.
    assert ids == ["demo:102", "demo:101", "demo:104"]
    assert all(parse(t["due"]) <= DEMO_TODAY + timedelta(days=3) for t in out["tasks"])
    assert "demo:105" in [t["task_id"] for t in data(server_at(), "get_upcoming")["tasks"]]


def test_get_upcoming_reports_work_status_and_warnings():
    store = demo_store()
    store.set_estimate("demo:101", 200, DEMO_TODAY)
    store.mark_missing("demo:104", DEMO_TODAY)
    out = data(server_at(store=store), "get_upcoming", days=3)
    tasks = {t["task_id"]: t for t in out["tasks"]}
    assert tasks["demo:101"] == {
        "task_id": "demo:101", "title": "Problem Set 7", "course": MATH,
        "due": "Mon Nov 30, 11:59 PM", "est_minutes": 200, "logged_minutes": 0,
        "remaining_minutes": 200, "status": "open"}
    assert tasks["demo:102"]["status"] == "overdue"
    assert tasks["demo:104"]["status"] == "missing"
    assert any("Discussion Post" in w and "isn't submitted" in w for w in out["warnings"])


def test_get_upcoming_by_course_drops_other_courses_and_their_warnings():
    server = server_at()
    math = data(server, "get_upcoming", course=MATH)
    assert math["tasks"] and {t["course"] for t in math["tasks"]} == {MATH}
    assert not any(HIST in w for w in math["warnings"])
    assert any(HIST in w for w in data(server, "get_upcoming", course=HIST)["warnings"])


@pytest.mark.parametrize("days", [0, -1, 15])
def test_get_upcoming_rejects_days_outside_the_fetched_window(days):
    result = call(server_at(), "get_upcoming", days=days)
    assert result.is_error
    assert "from 1 to 14" in result.content[0].text


def test_list_courses_gives_the_stored_names():
    assert data(server_at(), "list_courses") == {"courses": sorted([CS, MATH, HIST, BIO])}


def test_read_tools_never_write():
    store = demo_store()
    server = server_at(store=store)
    before = store.db.total_changes
    for tool in READ_TOOLS:
        call(server, tool)
    call(server, "get_upcoming", course=CS)
    assert store.db.total_changes == before


def test_no_result_contains_links_tokens_or_env_values(tmp_path, monkeypatch):
    secrets = {"CANVAS_TOKEN": "fakefakecanvasvalue", "ANTHROPIC_API_KEY": "fakefakeapivalue",
               "CANVAS_BASE_URL": "https://canvas.example.edu"}
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in secrets.items()))
    monkeypatch.chdir(tmp_path)
    link = "https://zoom.example.com/j/1?pwd=fakefakefakefake"
    store = Store(":memory:")
    store.upsert_task(Task(id="demo:1", title=f"Essay {link}", source="demo", course="ENG 1",
                           due=DEMO_TODAY - timedelta(hours=1), url=f"{link}&access_token=fakefake"),
                      DEMO_TODAY)
    store.upsert_task(Task(id="demo:2", title="Worksheet www.example.com/f?token=fakefake",
                           source="demo", course="ENG 1", due=DEMO_TODAY + timedelta(hours=20)),
                      DEMO_TODAY)

    meeting = Event(id="demo:event:x", title=f"Office hours {link}",
                    start=DEMO_TODAY.replace(hour=14), end=DEMO_TODAY.replace(hour=15))
    tasks = store.get_tasks()

    class Meeting(DemoSource):
        def fetch(self, start, end):  # runs on a worker thread, so it can't touch the store
            return SourceResult(source="demo", tasks=tasks, events=[meeting])

    assert not refresh([Meeting()], store, CONFIG, DEMO_TODAY).errors
    server = server_at(store=store)
    results = [call(server, tool) for tool in READ_TOOLS]
    results.append(call(server, "log_progress", task_id="demo:1", minutes=5, note=link))
    results.append(call(server, "log_progress", task_id=link, minutes=5))
    results += [call(server, t, course="ENG 1") for t in ("get_today_plan", "get_upcoming")]
    text = " ".join(r.content[0].text for r in results)
    assert "[link]" in text and "Office hours" in text and "Essay" in text
    for banned in ["://", "www.", "pwd=", "token=", *secrets.values()]:
        assert banned not in text, banned


def test_server_sees_a_plan_saved_after_it_started(tmp_path):
    """`compass brief` writes from another connection while the server keeps its own open."""
    path = str(tmp_path / "compass.db")
    server = server_at(store=Store(path))
    assert "message" in data(server, "get_today_plan")
    refresh([DemoSource()], Store(path), CONFIG, DEMO_TODAY)
    assert data(server, "get_today_plan")["blocks"]


def test_compass_mcp_demo_serves_the_demo_plan_over_stdio(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "compass.cli", "mcp", "--demo", "--dir", str(REPO)],
        cwd=str(tmp_path),
    )
    result = ask(stdio_client(params), lambda c: c.call_tool("get_today_plan", {}))
    assert not result.is_error
    assert json.loads(result.content[0].text) == data(server_at(), "get_today_plan")

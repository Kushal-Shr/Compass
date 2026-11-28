"""Writer agent with a fake LLM. No network."""

import json
from datetime import timedelta

from compass.agents.llm import BudgetExceeded, LLMError
from compass.agents.writer import SYSTEM, prompt_data, write_brief
from compass.cli import main
from compass.config import Config
from compass.connectors.demo import DemoSource
from compass.demo import DEMO_TODAY
from compass.orchestrator import brief_data, morning, refresh
from compass.store import Store

NOW = DEMO_TODAY
CONFIG = Config.model_validate({
    "timezone": "America/Chicago",
    "day_window": {"start": "08:00", "end": "23:00"},
    "protected": [{"title": "Dinner", "start": "18:00", "end": "19:00",
                   "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}],
    "planner": {"min_block_minutes": 25, "max_block_minutes": 90, "break_minutes": 10,
                "daily_cap_minutes": 360},
    "calendars": ["primary"],
    "models": {"writer": "claude-sonnet-5-5"},
    "budgets": {"writer": 100_000},
})


class FakeLLM:
    """Stands in for LLM: returns a fixed reply (or raises), and records what it was sent."""

    def __init__(self, reply="", error: Exception | None = None):
        self.reply, self.error = reply, error
        self.calls: list[dict] = []

    def call(self, agent, system, prompt, **kw):
        self.calls.append({"agent": agent, "system": system, "prompt": prompt, **kw})
        if self.error:
            raise self.error
        return self.reply


def demo_data():
    r = refresh([DemoSource()], Store(":memory:"), CONFIG, NOW)
    return brief_data(r, CONFIG, NOW)


def full_reply(data, drop: set[str] = frozenset()) -> str:
    """A well-behaved reply that mentions every due title except those in `drop`."""
    lines = ["A busy Monday: Problem Set 7 is due tonight.", "", "## Due soon", ""]
    lines += [f"- {t.title}" for t in data.due if t.title not in drop]
    return "\n".join(lines)


def test_complete_reply_is_used_with_code_built_header():
    data = demo_data()
    w = write_brief(data, FakeLLM(full_reply(data)))
    assert w.by == "claude" and w.note == ""
    assert w.text.startswith("# Compass brief: Monday, November 30\n")
    assert "A busy Monday" in w.text and "## Also due" not in w.text


def test_dropped_task_is_appended():
    data = demo_data()
    w = write_brief(data, FakeLLM(full_reply(data, drop={"Final Project: Route Planner"})))
    assert w.by == "claude"
    also = w.text.split("## Also due", 1)[1]
    assert "**Final Project: Route Planner**" in also
    assert also.count("\n- ") == 1  # only the dropped one
    assert "1 due item(s)" in w.note


def test_title_match_ignores_case_and_bold():
    data = demo_data()
    reply = full_reply(data).replace("- Problem Set 7", "- **problem set 7**")
    assert "## Also due" not in write_brief(data, FakeLLM(reply)).text


def test_llm_error_falls_back_to_template():
    data = demo_data()
    for error in (LLMError("Claude sign-in failed"), BudgetExceeded("writer: over budget")):
        w = write_brief(data, FakeLLM(error=error))
        assert w.by == "template"
        assert "## Today's plan" in w.text and "## Due in the next 14 days" in w.text
        assert w.text.rstrip().endswith("._")
        assert "Written from the template: Claude wasn't available" in w.text


def test_invented_time_falls_back_to_template():
    data = demo_data()
    reply = full_reply(data) + "\n- 06:15 Extra review session"
    w = write_brief(data, FakeLLM(reply))
    assert w.by == "template" and "time(s) not in the data" in w.note


def test_empty_reply_falls_back():
    assert write_brief(demo_data(), FakeLLM("  \n")).by == "template"


def test_prompt_data_has_no_urls_or_ids():
    data = demo_data()
    data.due[0] = data.due[0].model_copy(update={"url": "https://canvas.example.edu/x/1"})
    fake = FakeLLM(full_reply(data))
    write_brief(data, fake)
    prompt = fake.calls[0]["prompt"]
    assert "http" not in prompt and "example.edu" not in prompt
    assert "demo:" not in prompt  # no task IDs
    parsed = json.loads(prompt)
    assert set(parsed) == {"today", "now", "plan", "study_total", "didnt_fit", "due", "changes",
                           "warnings"}
    assert {t["title"] for t in parsed["due"]} == {t.title for t in data.due}
    assert all(set(t) <= {"title", "course", "due", "when", "work_left",
                          "missing_from_last_fetch"} for t in parsed["due"])


def test_call_is_cacheable_and_stable():
    data = demo_data()
    fake = FakeLLM(full_reply(data))
    write_brief(data, fake)
    call = fake.calls[0]
    assert call["agent"] == "writer" and call["system"] == SYSTEM
    assert "cache_system" not in call  # LLM's default (True) marks the system prompt
    assert NOW.strftime("%Y") not in SYSTEM  # nothing per-day in the cached prefix


def test_prompt_times_are_local():
    parsed = prompt_data(demo_data())
    assert parsed["plan"][0]["time"] == "08:00–09:00"
    assert parsed["due"][0]["due"] == "Sun Nov 29 23:59"


def test_morning_with_llm_and_fallback_logging(tmp_path):
    store = Store(":memory:")
    data = demo_data()
    path = morning([DemoSource()], store, CONFIG, NOW, brief_dir=tmp_path,
                   llm=FakeLLM(full_reply(data)))
    assert "A busy Monday" in path.read_text()
    store2 = Store(":memory:")
    morning([DemoSource()], store2, CONFIG, NOW + timedelta(hours=1), brief_dir=tmp_path,
            llm=FakeLLM(error=LLMError("down")))
    [(status, errors)] = store2.db.execute("SELECT status, errors FROM runs").fetchall()
    assert status == "partial" and "writer (Claude wasn't available (down))" in errors


def test_cli_no_llm_flag_uses_template(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(
        'timezone: America/Chicago\n'
        'day_window: {start: "08:00", end: "23:00"}\n'
        'planner: {min_block_minutes: 25, max_block_minutes: 90, break_minutes: 10,'
        ' daily_cap_minutes: 360}\n'
        'calendars: [primary]\n'
        'models: {writer: claude-sonnet-5-5}\n'
        'budgets: {writer: 100000}\n')
    assert main(["brief", "--demo", "--no-llm"]) == 0
    out = capsys.readouterr().out
    assert "## Due in the next 14 days" in out and "Written from the template" not in out

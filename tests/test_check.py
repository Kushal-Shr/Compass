"""`compass check`: does a saved brief have every assignment due soon? No network."""

from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from compass import cli
from compass.config import Secrets, load_config
from compass.connectors.base import SourceResult
from compass.connectors.canvas import CanvasError
from compass.connectors.demo import DemoSource
from compass.demo import DEMO_TODAY
from compass.models import Task
from compass.orchestrator import SourceFailed, brief_data, check_brief, refresh
from compass.outputs.brief import not_listed, render_template
from compass.store import Store

REPO = Path(__file__).resolve().parent.parent
CONFIG = load_config(REPO / "config.yaml")
NOW = DEMO_TODAY
TZ = CONFIG.tz
TODAY = NOW.date()


def demo_brief() -> tuple[str, list[Task]]:
    store = Store(":memory:")
    data = brief_data(refresh([DemoSource()], store, CONFIG, NOW), CONFIG, NOW)
    return render_template(data), data.due


def task(title: str, days: float = 2, course: str = "FAKE 1", hour: int = 23, task_id: str = "",
         submitted: bool = False) -> Task:
    due = datetime(TODAY.year, TODAY.month, TODAY.day, hour, 59, tzinfo=TZ) + timedelta(days=days)
    return Task(id=task_id or f"canvas:{title}:{course}:{days}", title=title, source="canvas",
                course=course, due=due, submitted=submitted)


def writer_style(*lines: str, extra: str = "") -> str:
    return ("# Compass brief\n\nBusy day.\n\n## Today's plan\n\n- 08:00–09:00 **Study:** Planned only\n\n"
            "## Due soon\n\n### Today\n\n" + "\n".join(lines) + "\n\n## Warnings\n\n- None.\n" + extra)


def missing(text: str, tasks: list[Task]) -> list[str]:
    return [t.id for t in not_listed(text, tasks, TZ)]


# --- matching ----------------------------------------------------------------------------------

def test_a_complete_template_brief_has_everything():
    text, due = demo_brief()
    assert due and not_listed(text, due, TZ) == []


def test_one_task_left_out_is_found():
    text, due = demo_brief()
    gone = next(t for t in due if t.id == "demo:104")
    lines = text.split("\n")
    kept = [l for l in lines if not (l.startswith("- **") and gone.title in l)]
    assert len(kept) == len(lines) - 1
    assert [t.id for t in not_listed("\n".join(kept), due, TZ)] == ["demo:104"]


def test_the_writers_format_and_appended_items_count():
    tasks = [task("Essay [draft]", task_id="a"), task("Lab 2", task_id="b")]
    text = writer_style("- Essay \\[draft\\] (FAKE 1) – due 23:59",
                        extra="\n## Also due\n\n- **lab  2** (FAKE 1)\n")
    assert missing(text, tasks) == []


def test_a_title_inside_a_longer_one_doesnt_count():
    tasks = [task("Assignment 1", task_id="one"), task("Assignment 10", task_id="ten")]
    assert missing(writer_style("- Assignment 10 (FAKE 1) 23:59"), tasks) == ["one"]
    assert missing(writer_style("- Assignment 1 (FAKE 1) 23:59"), tasks) == ["ten"]


def test_a_longer_title_claims_its_line_first():
    tasks = [task("Lab 2", task_id="short"), task("Lab 2: Report", task_id="long")]
    assert missing(writer_style("- Lab 2: Report (FAKE 1) 23:59"), tasks) == ["short"]
    both = writer_style("- Lab 2: Report (FAKE 1) 23:59", "- Lab 2 (FAKE 1) 23:59")
    assert missing(both, tasks) == []


def test_two_tasks_with_one_title_need_two_lines():
    tasks = [task("Quiz 1", course="FAKE 1", task_id="a"),
             task("Quiz 1", course="FAKE 2", task_id="b", hour=11)]
    assert missing(writer_style("- Quiz 1 (FAKE 2) 11:59"), tasks) == ["a"]
    assert missing(writer_style("- Quiz 1 (FAKE 1) 23:59"), tasks) == ["b"]
    assert missing(writer_style("- Quiz 1 (FAKE 1) 23:59", "- Quiz 1 (FAKE 2) 11:59"), tasks) == []


@pytest.mark.parametrize("text", [
    writer_style("- Nothing here"),  # "Planned only" is in the plan, not the due list
    writer_style("- x", extra="\n## Internships\n\n- Planned only\n"),
    "# Compass brief\n\nPlanned only\n",
])
def test_only_the_due_list_counts(text):
    assert missing(text, [task("Planned only", task_id="p")]) == ["p"]


# --- the workflow ------------------------------------------------------------------------------

class Canvas:
    name = "canvas"

    def __init__(self, *tasks, error=None):
        self.tasks, self.error, self.window = list(tasks), error, None

    def fetch(self, start, end):
        self.window = (start, end)
        result = SourceResult(source=self.name, tasks=self.tasks)
        return result.model_copy(update={"error": self.error}) if self.error else result


def saved(tmp_path: Path, text: str, day: date = TODAY) -> Path:
    (tmp_path / "briefs").mkdir(exist_ok=True)
    (tmp_path / "briefs" / f"{day}.md").write_text(text)
    return tmp_path / "briefs"


def runs(store: Store) -> list[tuple]:
    return [tuple(r) for r in store.db.execute("SELECT workflow, status, errors FROM runs")]


def test_only_unsubmitted_work_in_the_14_days_is_expected(tmp_path):
    source = Canvas(task("Today", 0, hour=0), task("Last day", 13), task("Too far", 14, hour=0),
                    task("Yesterday", -1), task("Handed in", 1, submitted=True),
                    Task(id="canvas:u", title="Undated", source="canvas"))
    store = Store(":memory:")
    result = check_brief(source, store, CONFIG, NOW, TODAY, saved(tmp_path, writer_style(
        "- Today (FAKE 1)", "- Last day (FAKE 1)")))
    assert [t.title for t in result.expected] == ["Today", "Last day"] and result.missing == []
    start, end = source.window
    assert (start.date(), end.date(), start.hour) == (TODAY, TODAY + timedelta(days=14), 0)
    assert runs(store) == [("check", "ok", "")]


def test_a_missing_task_is_reported_and_logged_without_its_title(tmp_path):
    store = Store(":memory:")
    result = check_brief(Canvas(task("SECRET")), store, CONFIG, NOW, TODAY,
                         saved(tmp_path, writer_style("- nothing")))
    assert [t.title for t in result.missing] == ["SECRET"]
    assert runs(store) == [("check", "failed", "1 missing from the brief")]


def test_a_failed_fetch_is_not_a_pass(tmp_path):
    store = Store(":memory:")
    with pytest.raises(SourceFailed, match="down"):
        check_brief(Canvas(error="down"), store, CONFIG, NOW, TODAY, saved(tmp_path, "x"))
    assert runs(store)[0][1] == "failed"


# --- command line ------------------------------------------------------------------------------

def test_compass_check_demo(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    assert cli.main(["check", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "ok       Problem Set 7" in out and "All of them are in the brief for 2026-11-30" in out
    assert cli.main(["check", "--demo", "--date", "2026-01-01"]) == 1
    assert "no brief for 2026-01-01" in capsys.readouterr().err


@pytest.fixture
def real(tmp_path, monkeypatch):
    """Real mode in an empty folder, with a made-up Canvas."""
    (tmp_path / "config.yaml").write_text((REPO / "config.yaml").read_text())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "load_env", lambda: Secrets(
        canvas_base_url="https://canvas.example.edu", canvas_token="fakefakefakefake"))

    def canvas(source):
        monkeypatch.setattr(cli, "CanvasSource", lambda *a: source)

    return tmp_path, canvas


def due_today(title: str) -> Task:
    now = datetime.now(TZ)
    return Task(id=f"canvas:{title}", title=title, source="canvas",
                due=now.replace(hour=23, minute=59))


def test_compass_check_fails_on_a_missing_assignment(real, capsys):
    folder, canvas = real
    today = datetime.now(TZ).date()
    saved(folder, writer_style("- Listed 23:59"), today)
    canvas(Canvas(due_today("Listed"), due_today("Forgotten")))
    assert cli.main(["check"]) == 1
    out = capsys.readouterr().out
    assert "MISSING  Forgotten" in out and "ok       Listed" in out
    assert "1 of 2 are missing" in out
    canvas(Canvas(due_today("Listed")))
    assert cli.main(["check", "--date", str(today)]) == 0


def test_compass_check_without_a_brief_or_canvas(real, monkeypatch, capsys):
    folder, canvas = real
    assert cli.main(["check"]) == 1
    assert "Run `compass brief` first" in capsys.readouterr().err
    saved(folder, "x", datetime.now(TZ).date())

    def refused(*args):
        raise CanvasError("token rejected")

    monkeypatch.setattr(cli, "CanvasSource", refused)
    assert cli.main(["check"]) == 1
    assert "Check failed: token rejected" in capsys.readouterr().err
    monkeypatch.setattr(cli, "load_env", lambda: Secrets())
    assert cli.main(["check"]) == 1
    assert "CANVAS_TOKEN" in capsys.readouterr().err

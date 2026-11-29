"""Shared read queries (D4): the brief, the MCP tools and the dashboard ask these, so
"what's due" can't mean different things in different places. Read-only: nothing here writes.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel

from .config import Config
from .engine.warnings import Warning, check
from .models import DayPlan, Internships, Task
from .store import Store

DUE_SOON_DAYS = 14  # also how far ahead sources are fetched, so nothing later is complete

Status = Literal["open", "overdue", "missing"]


class UnknownCourse(ValueError):
    def __init__(self, name: str, known: list[str]):
        listed = ", ".join(known) if known else "none yet (run `compass brief`)"
        super().__init__(f"No stored tasks for course {name!r}. Known courses: {listed}.")


class PlanView(BaseModel):
    plan: DayPlan                       # with a course, only that course's study blocks
    tasks: dict[str, Task]              # every task the blocks or `unplaced` refer to
    course: str | None = None           # the stored name, when filtered
    other_study_blocks: int = 0         # study blocks left out by the course filter


class Upcoming(BaseModel):
    tasks: list[Task]
    warnings: list[Warning]
    course: str | None = None


def due_soon(tasks: list[Task], now: datetime, days: int = DUE_SOON_DAYS) -> list[Task]:
    """Every task that isn't submitted and is due before `now + days`, overdue included."""
    end = now + timedelta(days=days)
    due = [t for t in tasks if not t.submitted and t.due is not None and t.due <= end]
    return sorted(due, key=lambda t: (t.due, t.id))


def task_status(task: Task, now: datetime) -> Status:
    """For tasks from `due_soon`. Missing wins over overdue, as in the warnings."""
    if task.missing:
        return "missing"
    return "overdue" if task.due is not None and task.due <= now else "open"


def course_names(tasks: list[Task]) -> list[str]:
    return sorted({t.course for t in tasks if t.course})


def courses(store: Store) -> list[str]:
    """Course names exactly as stored."""
    return course_names(store.get_tasks())


def _match_course(tasks: list[Task], name: str) -> str:
    """The stored spelling of `name`, ignoring case and outer spaces."""
    known = course_names(tasks)
    if name in known:
        return name
    wanted = name.strip().casefold()
    for course in known:
        if course.strip().casefold() == wanted:
            return course
    raise UnknownCourse(name, known)


def today_plan(store: Store, config: Config, now: datetime,
               course: str | None = None) -> PlanView | None:
    """Today's saved plan, or None if none was saved. Never re-plans."""
    plan = store.get_plan(now.astimezone(config.tz).date())
    if plan is None:
        return None
    all_tasks = store.get_tasks()
    by_id = {t.id: t for t in all_tasks}
    other = 0
    if course is not None:
        course = _match_course(all_tasks, course)

        def mine(task_id: str | None) -> bool:
            return task_id in by_id and by_id[task_id].course == course

        study = [b for b in plan.blocks if b.kind == "study"]
        kept = [b for b in study if mine(b.task_id)]
        other = len(study) - len(kept)
        plan = DayPlan(date=plan.date, blocks=kept,
                       unplaced=[i for i in plan.unplaced if mine(i)])
    used = {b.task_id for b in plan.blocks} | set(plan.unplaced)
    return PlanView(plan=plan, tasks={i: by_id[i] for i in used if i in by_id},
                    course=course, other_study_blocks=other)


def today_internships(store: Store, config: Config, now: datetime) -> Internships | None:
    """The list the last run saved today, or None. Never searches or re-picks."""
    return store.get_internships(now.astimezone(config.tz).date())


def upcoming(store: Store, config: Config, now: datetime, days: int = 7,
             course: str | None = None) -> Upcoming:
    """Open tasks due within `days` (overdue included), plus the same warnings the brief shows.

    With a course, warnings about other courses' tasks are dropped. Warnings about a whole day
    (no task) are kept.
    """
    tasks = store.get_tasks()
    warnings = check(tasks, store.get_events(), config, now)
    if course is not None:
        course = _match_course(tasks, course)
        tasks = [t for t in tasks if t.course == course]
        ids = {t.id for t in tasks}
        warnings = [w for w in warnings if w.task_id is None or w.task_id in ids]
    return Upcoming(tasks=due_soon(tasks, now, days), warnings=warnings, course=course)

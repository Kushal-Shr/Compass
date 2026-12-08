"""Shared read queries (D4): the brief, the MCP tools and the dashboard ask these, so
"what's due" can't mean different things in different places. Read-only: nothing here writes.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel

from .config import Config, Profile
from .engine.applications import ApplicationsView, view as applications_view
from .engine.jobs import DEFAULT_HOURS, dedupe, filter_jobs, find_to_job
from .engine.warnings import Warning, check
from .models import DayPlan, Internships, Task
from .store import Store

DUE_SOON_DAYS = 14  # also how far ahead sources are fetched, so nothing later is complete

HUNT_KNOWN_CAP = 100  # known listings given to a hunt, to keep the chat's usage down
_CHECKED_BOARDS = {"greenhouse", "lever"}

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


def applications(store: Store, config: Config, now: datetime) -> ApplicationsView:
    """Where every tracked application stands and which follow-ups are due today."""
    return applications_view(store.get_application_events(), now.astimezone(config.tz).date())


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


class JobHunt(BaseModel):
    """What a chat hunt is told. From the profile: roles, locations, season and kinds only."""

    roles: list[str]
    locations: list[str]
    season: str
    looking_for: str             # in words, e.g. "Summer 2027 internships"
    today: date
    earliest: date               # the oldest posting date that's accepted
    github_lists: list[str]      # read by Compass already, as are known company boards
    known: list[tuple[str, str]]  # (company, link) of recent listings, to skip
    known_left_out: int


def job_hunt(store: Store, profile: Profile, config: Config, now: datetime) -> JobHunt:
    """The search brief for a hunt. Known listings are the recent ones a hunt could run into:
    chat finds first, then the rest, newest first. Company boards are left out, since the hunt is
    told to skip those sites."""
    local = now.astimezone(config.tz)
    looking_for = profile.active(local.date()).describe()
    profile = profile.on(local.date())
    saved = store.get_jobs(datetime.min.replace(tzinfo=timezone.utc))
    finds = [find_to_job(f) for f in store.get_job_finds()]
    ids = {j.id for j in saved}
    recent = filter_jobs(dedupe(saved + [j for j in finds if j.id not in ids]), profile, local)
    recent = [j for j in recent if j.url and not set(j.sources) <= _CHECKED_BOARDS]
    recent.sort(key=lambda j: "chat" not in j.sources)  # stable: newest first within each
    return JobHunt(
        roles=profile.roles, locations=profile.locations, season=profile.season,
        looking_for=looking_for, today=local.date(), earliest=local.date() - timedelta(days=DEFAULT_HOURS // 24 - 1),
        github_lists=config.jobs.github_repos
        + (config.jobs.new_grad_repos if "new_grad" in profile.kinds else []),
        known=[(j.company, j.url) for j in recent[:HUNT_KNOWN_CAP]],
        known_left_out=max(len(recent) - HUNT_KNOWN_CAP, 0))

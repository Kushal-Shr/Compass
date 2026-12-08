"""The `compass` MCP server (stdio). An entry point: `compass mcp` passes in the store, settings
and clock. It formats what `views` returns and holds no logic of its own.

Only `log_*` tools write, and only by adding rows to append-only user tables (D7). Every other
tool is read-only. After a row is added, the entry point's `share` (if any) uploads it, which
also refreshes the local database from the shared one.

Stdout carries the protocol, so nothing here may print. Use `logging`, which writes to stderr.

Tools that use the store are `async`, so they run on the thread that opened the SQLite
connection. Plain functions would run on worker threads.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .. import views
from ..config import Config, Profile
from ..models import STATUSES, Block, Task
from ..orchestrator import application_kit, log_job_find, track_application
from ..store import Store

_URL = re.compile(r"(?:\b[a-z][a-z0-9+.-]*://|\bwww\.)\S+", re.IGNORECASE)


def _text(value: str) -> str:
    """Titles come from Canvas and calendars and can hold meeting or file links with tokens."""
    return _URL.sub("[link]", value)


def _day(d: date) -> str:
    return f"{d:%a %b} {d.day}"


def _json(data: dict) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False)


def build_server(store: Store, config: Config, clock: Callable[[], datetime],
                 share: Callable[[], bool] | None = None,
                 profile: Profile | None = None,
                 resume_folder: Path | None = None) -> MCPServer:
    """`clock` returns an aware datetime in the configured timezone. `share` uploads what was
    just logged and says whether it worked. It must not print or raise. `profile` is only for
    `get_job_hunt` and the application kit. `resume_folder` is where tailored PDFs are."""
    server = MCPServer("compass", log_level="WARNING")

    def when(dt: datetime) -> str:
        """Local time written out: "Mon Dec 7, 2:00 PM"."""
        local = dt.astimezone(config.tz)
        return f"{_day(local.date())}, {local.hour % 12 or 12}:{local:%M %p}"

    def block(b: Block, view: views.PlanView) -> dict:
        out = {"start": when(b.start), "end": when(b.end), "kind": b.kind, "title": _text(b.title)}
        if b.task_id:
            out["task_id"] = b.task_id
            if b.task_id in view.tasks:
                out["course"] = _text(view.tasks[b.task_id].course)
        return out

    def task(t: Task, now: datetime) -> dict:
        return {"task_id": t.id, "title": _text(t.title), "course": _text(t.course),
                "due": when(t.due), "est_minutes": t.est_minutes,
                "logged_minutes": t.done_minutes, "remaining_minutes": t.remaining_minutes,
                "status": views.task_status(t, now)}

    def uploaded(out: dict) -> dict:
        """Share a new row, if sharing is on, and say how it went."""
        if share is not None:
            out["uploaded"] = share()
            if not out["uploaded"]:
                out["note"] = ("Saved on this laptop, but not uploaded yet. It uploads with the "
                               "next log or `compass sync`.")
        return out

    @server.tool()
    def ping() -> str:
        """Check that Compass is connected. Returns the current local time."""
        return f"Compass is connected. Local time: {clock():%a %Y-%m-%d %H:%M %Z}"

    @server.tool(structured_output=False)
    async def get_today_plan(course: str | None = None) -> str:
        """Today's saved study plan, in time order. Pass a course name (see list_courses) to get
        only that course's study blocks, plus a count of the other study blocks."""
        now = clock()
        today = _day(now.astimezone(config.tz).date())
        try:
            view = views.today_plan(store, config, now, course)
        except views.UnknownCourse as exc:
            raise ToolError(_text(str(exc))) from None
        if view is None:
            return _json({"date": today, "message":
                          "No plan is saved for today. Tell the user to run `compass brief`."})
        out: dict = {"date": today}
        if view.course is not None:
            out["course"] = _text(view.course)
        out["blocks"] = [block(b, view) for b in view.plan.blocks]
        if view.course is not None:
            out["other_study_blocks"] = view.other_study_blocks
        if view.plan.unplaced:
            out["didnt_fit_today"] = [
                {"task_id": i, "title": _text(view.tasks[i].title) if i in view.tasks else i}
                for i in view.plan.unplaced]
        return _json(out)

    @server.tool(structured_output=False)
    async def get_upcoming(days: int = 7, course: str | None = None) -> str:
        """Unsubmitted tasks due in the next `days` days (1 to 14), overdue ones included, with
        estimated, logged and remaining minutes, plus Compass's warnings for the next 14 days.
        Pass a course name (see list_courses) to narrow it."""
        if not 1 <= days <= views.DUE_SOON_DAYS:
            raise ToolError(f"days must be from 1 to {views.DUE_SOON_DAYS}: Compass only fetches "
                            "that far ahead.")
        now = clock()
        try:
            found = views.upcoming(store, config, now, days, course)
        except views.UnknownCourse as exc:
            raise ToolError(_text(str(exc))) from None
        out: dict = {"now": when(now), "days": days}
        if found.course is not None:
            out["course"] = _text(found.course)
        out["tasks"] = [task(t, now) for t in found.tasks]
        out["warnings"] = [_text(w.message) for w in found.warnings]
        return _json(out)

    @server.tool(structured_output=False)
    async def list_courses() -> str:
        """Course names exactly as Compass stores them. Use one as the `course` argument."""
        return _json({"courses": [_text(c) for c in views.courses(store)]})

    @server.tool(structured_output=False)
    async def get_applications(status: str | None = None) -> str:
        """The internships the user is tracking: where each stands, when they applied and which
        follow-ups are due. `status` (saved, applied, interview, offer, rejected or withdrawn)
        narrows the list. Read-only: only the user records changes."""
        if status is not None and status not in STATUSES:
            raise ToolError(f"status is one of {', '.join(STATUSES)}.")
        found = views.applications(store, config, clock())

        def item(a) -> dict:
            out = {"job_id": a.job_id, "company": _text(a.company), "title": _text(a.title),
                   "status": a.status,
                   "applied": _day(a.applied_on) if a.applied_on else None,
                   "updated": _day(a.updated_on),
                   "follow_up": _day(a.follow_up_on) if a.follow_up_on else None}
            if a.note:
                out["note"] = _text(a.note)
            return out

        return _json({
            "applied_this_week": found.applied_this_week,
            "follow_ups_due": [item(a) for a in found.follow_ups],
            "applications": [item(a) for a in found.applications if status in (None, a.status)]})

    @server.tool(structured_output=False)
    async def get_application_kit(job_id: str) -> str:
        """For filling ONE application the user named: the job, its apply link, the tailored
        resume and cover letter files on their computer, and the only answers you may type. Leave
        every other field blank and list it. Never press the final Submit button, create an
        account, type a password, solve a CAPTCHA, accept terms or sign. Read-only."""
        try:
            kit = application_kit(store, job_id, profile, resume_folder)
        except (KeyError, ValueError) as exc:
            raise ToolError(_text(str(exc.args[0]))) from None
        out = kit.model_dump()
        out["company"], out["title"] = _text(kit.company), _text(kit.title)
        return json.dumps(out, ensure_ascii=False)  # the links are the point, so not hidden

    @server.tool(structured_output=False)
    async def log_application(job_id: str, status: str) -> str:
        """Record what the user says happened with an application: saved, applied, interview,
        offer, rejected or withdrawn. Only call it after the user tells you (for "applied": that
        they pressed Submit). Each call adds a new entry that can't be edited or removed. If the
        result says `uploaded` is false, the entry is saved: don't log it again."""
        if status not in STATUSES:
            raise ToolError(f"status is one of {', '.join(STATUSES)}. Nothing was logged.")
        now = clock()
        try:
            app = track_application(
                store, job_id, status, now, now.astimezone(config.tz).date(),
                via={"saved": "save", "applied": "apply"}.get(status, "status"),
                folder=resume_folder,
                resume_name=profile.resume_name if profile else "resume")
        except (KeyError, ValueError) as exc:
            raise ToolError(_text(f"{exc.args[0]} Nothing was logged.")) from None
        return _json(uploaded({
            "job_id": app.job_id, "company": _text(app.company), "title": _text(app.title),
            "status": app.status,
            "follow_up": _day(app.follow_up_on) if app.follow_up_on else None}))

    @server.tool(structured_output=False)
    async def log_progress(task_id: str, minutes: int, note: str = "") -> str:
        """Record time the user says they spent on a task (1 to 600 minutes) and return the time
        remaining. Only log a number the user gave you. Each call adds a new entry that can't be
        edited or removed, so log a session once. Get task_id from get_today_plan or
        get_upcoming. If the result says `uploaded` is false, the entry is saved: don't log it
        again, and pass the note on to the user."""
        try:
            store.add_progress(task_id, minutes, note, "mcp", clock())
        except KeyError:
            raise ToolError(_text(f"Unknown task ID {task_id!r}. Use a task_id from "
                                  "get_today_plan or get_upcoming. Nothing was logged.")) from None
        except ValueError as exc:
            raise ToolError(f"{exc}. Nothing was logged.") from None
        t = next(t for t in store.get_tasks() if t.id == task_id)
        out = {"task_id": t.id, "title": _text(t.title), "logged_now": minutes,
               "logged_minutes": t.done_minutes, "est_minutes": t.est_minutes,
               "remaining_minutes": t.remaining_minutes}
        return _json(uploaded(out))  # after reading the task: sharing can replace the table

    @server.tool(structured_output=False)
    async def get_job_hunt() -> str:
        """For an internship (and, when `looking_for` says so, new-grad job) hunt: what to search
        for, the oldest posting date accepted, the
        sites Compass already covers, and recent listings it already has. Call it before
        searching."""
        if profile is None:
            raise ToolError("Compass has no usable profile. Tell the user to copy "
                            "profile.example.yaml to profile.yaml, fill it in, and restart "
                            "Claude Desktop.")
        hunt = views.job_hunt(store, profile, config, clock())
        return _json({
            "roles": hunt.roles, "locations": hunt.locations, "season": hunt.season,
            "looking_for": hunt.looking_for,
            "country": "United States (including remote roles open to the US)",
            "today": hunt.today.isoformat(),
            "oldest_posted_date_accepted": hunt.earliest.isoformat(),
            "already_covered": {
                "company_boards": "Greenhouse and Lever boards Compass already watches",
                "github_lists": hunt.github_lists},
            "known_listings": [{"company": _text(company), "url": url}
                               for company, url in hunt.known],
            "known_listings_not_shown": hunt.known_left_out})

    @server.tool(structured_output=False)
    async def log_job(company: str, title: str, location: str, url: str,
                      posted_date: str) -> str:
        """Save one internship posting you opened and read. `url` is its https link,
        `posted_date` the date the page shows, as YYYY-MM-DD (never guess one), and `location`
        "City, ST" or "Remote". Entries can't be edited or removed. `already_known` means Compass
        had it already. If the result says `uploaded` is false, the entry is saved: don't log it
        again."""
        try:
            found = log_job_find(store, company, title, location, url, posted_date,
                                 clock().astimezone(config.tz))
        except ValueError as exc:
            raise ToolError(f"{exc}. Nothing was logged.") from None
        out = {"company": _text(found.job.company), "title": _text(found.job.title),
               "logged": found.added, "already_known": found.known}
        return _json(uploaded(out) if found.added else out)

    return server

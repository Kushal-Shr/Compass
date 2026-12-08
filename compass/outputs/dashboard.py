"""The local dashboard: today's plan, deadlines, warnings and internships on one page.

An entry point like the MCP server: `compass dashboard` passes in how to open the store, the
settings and the clock, and this formats what `views` returns. It never writes, fetches or calls
Claude.

The page holds personal data, so it's served on 127.0.0.1 only, and only to requests addressed to
this machine (which stops a web page from reading it through a DNS name pointed here). It's plain
server-rendered HTML with no script. Every stored string is escaped, since titles and listings
come from outside.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from html import escape

import uvicorn
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import views
from ..config import Config
from ..engine.jobs import group_by_age
from ..models import STATUSES, Block, Job, Task
from ..store import Store
from .brief import (
    FLAG_TEXT, application_summary, day_label, due_groups, duration, job_status, work_left,
)

HOST = "127.0.0.1"  # never configurable: there's no login
PORT = 8765
REFRESH_SECONDS = 60  # keeps the highlighted block current

_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}

_CSS = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { background: #0b0f0c; color: #c9d6cc; margin: 0 auto; padding: 24px 16px 48px;
  max-width: 880px; font: 14px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
h1 { color: #7ee787; font-size: 18px; margin: 0 0 4px; }
h2 { color: #7ee787; font-size: 15px; margin: 32px 0 8px; padding-bottom: 4px;
  border-bottom: 1px solid #263229; }
h2::before { content: "## "; color: #5c7263; }
h3 { color: #e3b341; font-size: 14px; margin: 16px 0 4px; }
ul { list-style: none; margin: 0; padding: 0; }
li { padding: 3px 8px; border-left: 3px solid transparent; }
a { color: #79c0ff; }
.dim, .past, .break { color: #75877b; }
.time { display: inline-block; min-width: 13ch; }
.study .what { color: #e6f0e8; font-weight: bold; }
li.now { background: #16301f; border-left-color: #7ee787; color: #ffffff; }
.marker { color: #7ee787; font-weight: bold; }
.bad, .warnings li { color: #ffa198; }
.flag { color: #e3b341; }
.score { color: #7ee787; font-weight: bold; display: inline-block; min-width: 4ch; }
.jobs li { padding: 6px 8px; overflow-wrap: anywhere; }
.reason { display: block; color: #95a79b; padding-left: 4ch; }
"""


def _section(ident: str, title: str, body: list[str]) -> str:
    return f'<section id="{ident}"><h2>{escape(title)}</h2>\n' + "\n".join(body) + "\n</section>"


def _note(text: str) -> str:
    return f'<p class="dim">{escape(text)}</p>'


def _block(block: Block, view: views.PlanView, config: Config, now: datetime) -> str:
    start, end = block.start.astimezone(config.tz), block.end.astimezone(config.tz)
    current = block.start <= now < block.end
    state = "now" if current else "past" if block.end <= now else "later"
    task = view.tasks.get(block.task_id) if block.task_id else None
    title = block.title or ("Break" if block.kind == "break" else block.kind.capitalize())
    what = f"Study: {title}" if block.kind == "study" else title
    course = f' <span class="dim">({escape(task.course)})</span>' if task and task.course else ""
    mark = ' <span class="marker">&lt;- now</span>' if current else ""
    attr = ' aria-current="time"' if current else ""
    return (f'<li class="{escape(block.kind)} {state}"{attr}>'
            f'<span class="time">{start:%H:%M}–{end:%H:%M}</span> '
            f'<span class="what">{escape(what)}</span>{course}{mark}</li>')


def _today(view: views.PlanView | None, config: Config, now: datetime) -> str:
    if view is None:
        return _section("today", "Today", [_note(
            "No plan is saved for today. Run: compass brief")])
    body = []
    if view.plan.blocks:
        body.append('<ul class="timeline">')
        body += [_block(b, view, config, now) for b in view.plan.blocks]
        body.append("</ul>")
    study = sum(b.minutes for b in view.plan.blocks if b.kind == "study")
    body.append(_note(f"Study time: {duration(study)}." if study else "No study blocks today."))
    if view.plan.unplaced:
        names = ", ".join(view.tasks[i].title if i in view.tasks else i for i in view.plan.unplaced)
        body.append(_note(f"Didn't fit today: {names}."))
    return _section("today", "Today", body)


def _task(task: Task, config: Config, now: datetime) -> str:
    due = task.due.astimezone(config.tz)
    when = (f"was due {day_label(due.date())} {due:%H:%M}" if task.due <= now
            else f"due {due:%H:%M}")
    course = f' <span class="dim">({escape(task.course)})</span>' if task.course else ""
    status = views.task_status(task, now)
    flag = ' · <span class="flag">missing from the last fetch</span>' if status == "missing" else ""
    css = ' class="bad"' if status == "overdue" else ""
    return (f"<li{css}><strong>{escape(task.title)}</strong>{course} · {escape(when)} · "
            f"{escape(work_left(task))}{flag}</li>")


def _due(tasks: list[Task], config: Config, now: datetime) -> str:
    title = f"Due in the next {views.DUE_SOON_DAYS} days"
    if not tasks:
        return _section("due", title, [_note("Nothing due.")])
    body = []
    today = now.astimezone(config.tz).date()
    for label, group in due_groups(tasks, today, now, config.tz).items():
        body.append(f"<h3>{escape(label)}</h3>\n<ul>")
        body += [_task(t, config, now) for t in group]
        body.append("</ul>")
    return _section("due", title, body)


def _warnings(messages: list[str]) -> str:
    if not messages:
        return _section("warnings", "Warnings", [_note("None.")])
    items = "".join(f"<li>! {escape(m)}</li>" for m in messages)
    return _section("warnings", "Warnings", [f'<ul class="warnings">{items}</ul>'])


def _job(job: Job) -> str:
    flags = "".join(f' · <span class="flag">{escape(FLAG_TEXT.get(f, f))}</span>'
                    for f in job.flags)
    link = ""
    if job.url.lower().startswith(("https://", "http://")):  # never javascript: or the like
        link = (f' · <a href="{escape(job.url)}" target="_blank" rel="noopener noreferrer">'
                "apply</a>")
    reason = f'<span class="reason">{escape(job.reason)}</span>' if job.reason else ""
    score = "-" if job.score is None else job.score
    return (f'<li><span class="score">{score}</span><strong>{escape(job.company)}</strong>: '
            f'{escape(job.title)} · {escape(job.location or "Remote")}{flags}{link}{reason}</li>')


def _internships(store: Store, config: Config, now: datetime) -> str:
    found = views.today_internships(store, config, now)
    if found is None:
        return _section("internships", "Internships", [_note(
            "No internship list is saved for today. Run: compass brief")])
    # Ages count from when the list was made, so the groups match that run's brief.
    made = (found.selected_at or now).astimezone(config.tz)
    body = [_note(line) for line in job_status(found)]
    body.append(_note(f"List made at {made:%H:%M}."))
    for label, group in group_by_age(found.picks, made).items():
        if group:
            body.append(f"<h3>{escape(label[0].upper() + label[1:])}</h3>\n<ul class=\"jobs\">")
            body += [_job(j) for j in group]
            body.append("</ul>")
    return _section("internships", "Internships", body)


def _link(url: str, label: str) -> str:
    if not url.lower().startswith(("https://", "http://")):  # never javascript: or the like
        return ""
    return f' · <a href="{escape(url)}" target="_blank" rel="noopener noreferrer">{label}</a>'


def _applications(store: Store, config: Config, now: datetime) -> str:
    found = views.applications(store, config, now)
    if not found.applications:
        return _section("applications", "Applications", [_note(
            "None tracked yet. Run: compass apply <job-id>")])
    today = now.astimezone(config.tz).date()
    body = [_note(line) for line in application_summary(found)]
    for status in STATUSES:
        rows = [a for a in found.applications if a.status == status]
        if not rows:
            continue
        body.append(f"<h3>{escape(status.capitalize())}</h3>\n<ul class=\"jobs\">")
        for a in rows:
            when = (f"applied {day_label(a.applied_on)}" if a.applied_on
                    else f"{a.status} {day_label(a.updated_on)}")
            follow = ""
            if a.follow_up_on:
                due = a.follow_up_on <= today
                css = "flag" if due else "dim"
                word = "follow up now" if due else f"follow up {day_label(a.follow_up_on)}"
                follow = f' · <span class="{css}">{escape(word)}</span>'
            files = "".join(f" · {escape(f)}" for f in (a.resume_file, a.cover_file) if f)
            note = f'<span class="reason">{escape(a.note)}</span>' if a.note else ""
            body.append(f"<li><strong>{escape(a.company)}</strong>: {escape(a.title)} · "
                        f"{escape(when)}{follow}{files}{_link(a.url, 'posting')}{note}</li>")
        body.append("</ul>")
    return _section("applications", "Applications", body)


def render_page(store: Store, config: Config, now: datetime) -> str:
    local = now.astimezone(config.tz)
    plan = views.today_plan(store, config, now)
    upcoming = views.upcoming(store, config, now, days=views.DUE_SOON_DAYS)
    sections = [
        _today(plan, config, now),
        _due(upcoming.tasks, config, now),
        _warnings([w.message for w in upcoming.warnings]),
        _applications(store, config, now),
        _internships(store, config, now),
    ]
    return "\n".join([
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f'<meta http-equiv="refresh" content="{REFRESH_SECONDS}">',
        f"<title>Compass</title><style>{_CSS}</style></head><body>",
        f"<h1>compass &gt; {escape(day_label(local.date()))} {local:%H:%M}</h1>",
        '<p class="dim">Read-only. Shows what the last run saved.</p>',
        *sections,
        "</body></html>",
    ])


def build_app(open_store: Callable[[], Store], config: Config,
              clock: Callable[[], datetime]) -> FastAPI:
    """`open_store` runs when the server starts, on the thread that serves requests: a SQLite
    connection has to stay on its thread, which is also why the handler is `async`."""
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.store = open_store()
        yield
        app.state.store.db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[HOST, "localhost"])

    @app.get("/", response_class=HTMLResponse)
    async def page() -> HTMLResponse:
        return HTMLResponse(render_page(app.state.store, config, clock()), headers=_HEADERS)

    return app


def serve(app: FastAPI, port: int = PORT) -> None:
    """Serve until interrupted."""
    uvicorn.run(app, host=HOST, port=port, log_level="warning")

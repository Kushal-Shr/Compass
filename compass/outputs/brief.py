"""The morning brief: the data it shows, a plain Markdown template, and saving it.

Everything is shown in local time (`BriefData.timezone`). The internship section is built here
for both the template and the writer, so every picked listing, its flags and its link are exact.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from ..engine.jobs import DEFAULT_HOURS, group_by_age
from ..engine.warnings import Warning
from ..engine.applications import ACTIVE, ApplicationsView
from ..models import Application, Change, DayPlan, Internships, Job, Task
from ..views import DUE_SOON_DAYS

FLAG_TEXT = {"citizenship": "US citizenship required", "no_sponsorship": "no visa sponsorship",
             "advanced_degree": "advanced degree required", "new_grad": "new-grad full-time"}


class BriefData(BaseModel):
    date: date
    now: datetime
    timezone: str
    plan: DayPlan
    due: list[Task]           # not submitted, due before now + DUE_SOON_DAYS (overdue included)
    changes: list[Change]     # found by this run's merge, so "since the last run"
    warnings: list[Warning]
    errors: list[str]         # one line per source that failed
    notes: list[str] = []     # one line per source that wasn't configured
    titles: dict[str, str] = {}  # task ID -> title, to describe changes and unplaced tasks
    jobs: Internships | None = None  # None when internships weren't searched
    applications: ApplicationsView | None = None
    notice: str = ""  # something about to change, such as the job search switching

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


# --- formatting helpers -------------------------------------------------------------------

def duration(minutes: int) -> str:
    h, m = divmod(int(minutes), 60)
    if not h:
        return f"{m} min"
    return f"{h} h" if not m else f"{h} h {m} min"


def day_label(d: date) -> str:
    return f"{d:%a} {d:%b} {d.day}"


def _until(due: datetime, now: datetime) -> str:
    hours = (due - now).total_seconds() / 3600
    if hours < 0:
        return "overdue"
    if hours < 1:
        return "in under an hour"
    if hours < 48:
        return f"in {int(hours)} h"
    return f"in {int(hours // 24)} days"


def _course(task: Task) -> str:
    return f" ({task.course})" if task.course else ""


def work_left(task: Task) -> str:
    if task.remaining_minutes:
        return f"~{duration(task.remaining_minutes)} of work left"
    if task.done_minutes:  # the estimate is used up, but it isn't submitted
        return f"{duration(task.done_minutes)} logged, none left on the estimate"
    return "no time estimated"


def due_groups(tasks: list[Task], today: date, now: datetime,
               tz: ZoneInfo) -> dict[str, list[Task]]:
    """Tasks in due order under "Overdue", "Today, ...", "Tomorrow, ..." and then each day."""
    groups: dict[str, list[Task]] = {}
    for t in tasks:
        local_day = t.due.astimezone(tz).date()
        if t.due <= now:
            key = "Overdue"
        elif local_day == today:
            key = f"Today, {day_label(local_day)}"
        elif local_day == today + timedelta(days=1):
            key = f"Tomorrow, {day_label(local_day)}"
        else:
            key = day_label(local_day)
        groups.setdefault(key, []).append(t)
    return groups


def _change_line(c: Change, data: BriefData) -> str:
    title = data.titles.get(c.entity_id, c.entity_id)

    def local(iso: str | None) -> str:
        if not iso:
            return "none"
        dt = datetime.fromisoformat(iso).astimezone(data.tz)
        return f"{day_label(dt.date())} {dt:%H:%M}"

    if c.field == "due":
        return f"**{title}**: due date moved from {local(c.old)} to {local(c.new)}."
    if c.field == "status":
        if c.new == "missing":
            return f"**{title}** wasn't in the last fetch. It may have been removed or moved."
        return f"**{title}** is back after being missing."
    if c.field == "submitted":
        return (f"**{title}** is now marked submitted." if c.new == "1"
                else f"**{title}** is no longer marked submitted.")
    if c.field == "points":
        return f"**{title}**: points changed from {c.old} to {c.new}."
    if c.field == "title":
        return f"Renamed: **{c.old}** is now **{c.new}**."
    return f"**{title}**: {c.field} changed from {c.old} to {c.new}."


# --- template --------------------------------------------------------------------------------

def header_lines(data: BriefData) -> list[str]:
    """Title and source-status lines. Built by code for both the template and the writer."""
    lines = [f"# Compass brief: {data.date:%A}, {data.date:%B} {data.date.day}", ""]
    for error in data.errors:
        lines.append(f"> **Source failed:** {error}. Its data is from the last good run.")
    for note in data.notes:
        lines.append(f"> **Not configured:** {note}.")
    if data.notice:
        lines.append(f"> **Heads up:** {data.notice}")
    if data.errors or data.notes or data.notice:
        lines.append("")
    return lines


def change_lines(data: BriefData) -> list[str]:
    return [_change_line(c, data) for c in data.changes]


def due_line(t: Task, data: BriefData) -> str:
    due_local = t.due.astimezone(data.tz)
    when = (f"was due {day_label(due_local.date())} {due_local:%H:%M}" if t.due <= data.now
            else f"due {day_label(due_local.date())} {due_local:%H:%M} ({_until(t.due, data.now)})")
    flag = " · _missing from the last fetch_" if t.missing else ""
    return f"- **{t.title}**{_course(t)} · {when} · {work_left(t)}{flag}"


_URL = re.compile(r"(?:\b[a-z][a-z0-9+.-]*://|\bwww\.)\S+", re.IGNORECASE)
_MARKUP = str.maketrans({"[": "(", "]": ")", "<": "(", ">": ")", "`": "'", "*": ""})


def _plain(text: str) -> str:
    """One line of text from a public web page, unable to add links or markup to the brief."""
    return " ".join(_URL.sub("(link)", text).translate(_MARKUP).split())


def _href(url: str) -> str:
    """A listing's link (connectors keep only http and https), safe inside a Markdown link."""
    for char, code in ((" ", "%20"), ("(", "%28"), (")", "%29"), ("<", "%3C"), (">", "%3E")):
        url = url.replace(char, code)
    return url


def _job_lines(job: Job) -> list[str]:
    flags = "".join(f" · _{FLAG_TEXT.get(f, f)}_" for f in job.flags)
    lines = [f"- **{job.score}** · **{_plain(job.company)}**: {_plain(job.title)} · "
             f"{_plain(job.location) or 'Remote'}{flags}"]
    if job.reason:
        lines.append(f"  - {_plain(job.reason)}")
    if job.url:
        lines.append(f"  - [Apply]({_href(job.url)})")
    return lines


def _job_summary(found: Internships) -> str:
    shown = len(found.picks)
    what = f"from the last {DEFAULT_HOURS} hours scored {found.min_score} or higher"
    count = f"{shown} listing{'' if shown == 1 else 's'}"
    if not shown:
        return f"No listings {what} (fewer than {found.wanted})."
    if shown < found.wanted:
        return f"Only {count} {what}, fewer than {found.wanted}."
    if found.qualified > shown:
        return f"The best {shown} of {found.qualified} listings {what}."
    return f"{count} {what}."


def job_status(found: Internships) -> list[str]:
    """How many qualified, and anything that kept listings off the list."""
    lines = [_job_summary(found)]
    if found.unscored:
        lines.append(f"Not scored yet, so not listed: {found.unscored}.")
    return lines + [f"Scoring problem: {_plain(note)}." for note in found.notes]


def internship_lines(data: BriefData) -> list[str]:
    """The "Internships" section, or nothing if they weren't searched."""
    found = data.jobs
    if found is None:
        return []
    lines = ["## Internships", "", *job_status(found), ""]
    for label, group in group_by_age(found.picks, data.now.astimezone(data.tz)).items():
        if group:
            lines += [f"### {label[0].upper() + label[1:]}", ""]
            for job in group:
                lines += _job_lines(job)
            lines.append("")
    return lines


def application_summary(found: ApplicationsView) -> list[str]:
    """"2 applied this week. 1 follow-up due." and how many are at each stage."""
    due = len(found.follow_ups)
    lines = [f"{found.applied_this_week} applied this week. "
             f"{due} follow-up{'' if due == 1 else 's'} due."]
    counts = [(s, sum(1 for a in found.applications if a.status == s)) for s in ACTIVE]
    stages = ", ".join(f"{n} {s}" for s, n in counts if n)
    return lines + ([f"Open: {stages}."] if stages else [])


def follow_up_line(a: Application, today: date) -> str:
    since = ""
    if a.applied_on:
        days = (today - a.applied_on).days
        since = f" · applied {day_label(a.applied_on)} ({days} day{'' if days == 1 else 's'} ago)"
    when = "due today" if a.follow_up_on == today else f"was due {day_label(a.follow_up_on)}"
    return f"{a.company} — {a.title}{since} · follow-up {when}"


def application_lines(data: BriefData) -> list[str]:
    """The "Applications" section, or nothing while none are tracked."""
    found = data.applications
    if found is None or not found.applications:
        return []
    lines = ["## Applications", "", *application_summary(found), ""]
    if found.follow_ups:
        lines += [f"- {_plain(follow_up_line(a, data.date))}" for a in found.follow_ups] + [""]
    return lines


def render_template(data: BriefData) -> str:
    tz = data.tz
    lines = header_lines(data)

    # Today's plan
    lines += ["## Today's plan", ""]
    shown = [b for b in data.plan.blocks if b.kind != "break"]
    if shown:
        lines += ["| Time | What |", "|---|---|"]
        for b in shown:
            when = f"{b.start.astimezone(tz):%H:%M}–{b.end.astimezone(tz):%H:%M}"
            what = {"study": f"**Study:** {b.title}", "protected": f"_{b.title}_"}.get(b.kind, b.title)
            lines.append(f"| {when} | {what} |")
        lines.append("")
    study = sum(b.minutes for b in data.plan.blocks if b.kind == "study")
    if study:
        lines.append(f"Study time: {duration(study)}, with short breaks between blocks.")
    else:
        lines.append("No study blocks today.")
    if data.plan.unplaced:
        names = ", ".join(data.titles.get(i, i) for i in data.plan.unplaced)
        lines.append(f"Didn't fit today: {names}.")
    lines.append("")

    # Due soon
    lines += [f"## Due in the next {DUE_SOON_DAYS} days", ""]
    if not data.due:
        lines += ["Nothing due.", ""]
    groups = due_groups(data.due, data.date, data.now, tz)
    for key, tasks in groups.items():
        lines += [f"### {key}", ""]
        for t in tasks:
            due_local = t.due.astimezone(tz)
            when = (f"was due {day_label(due_local.date())} {due_local:%H:%M}" if t.due <= data.now
                    else f"due {due_local:%H:%M} ({_until(t.due, data.now)})")
            flag = " · _missing from the last fetch_" if t.missing else ""
            lines.append(f"- **{t.title}**{_course(t)} · {when} · {work_left(t)}{flag}")
        lines.append("")

    # What changed
    lines += ["## What changed", ""]
    if data.changes:
        lines += [f"- {line}" for line in change_lines(data)]
    else:
        lines.append("No changes since the last run.")
    lines.append("")

    # Warnings
    lines += ["## Warnings", ""]
    if data.warnings:
        lines += [f"- {w.message}" for w in data.warnings]
    else:
        lines.append("None.")
    lines.append("")

    lines += application_lines(data)
    lines += internship_lines(data)
    return "\n".join(lines)


# --- reading a saved brief -------------------------------------------------------------------

def match_text(text: str) -> str:
    """Text as compared between titles and a brief: no bold or escapes, one space, any case."""
    return " ".join(text.replace("**", "").replace("\\", "").split()).casefold()


def _due_list(text: str) -> list[str]:
    """The lines under "## Due ..." and "## Also due", from the template or the writer."""
    lines, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().casefold().startswith(("due", "also due"))
        elif inside and line.strip() and not line.startswith("#"):
            lines.append(match_text(line))
    return lines


def not_listed(text: str, tasks: list[Task], tz: ZoneInfo) -> list[Task]:
    """The tasks with no line of their own in the brief's due list, in due order.

    One line accounts for one task, so two tasks sharing a title need two lines. A title only
    counts as a whole ("Lab 1" isn't found in "Lab 10"), and longer titles claim their lines
    first. Among equal ones, a line with the course and due time goes to that task.
    """
    lines = _due_list(text)
    waiting: list[Task] = []

    def length(t: Task) -> int:
        return len(match_text(t.title))

    for _, group in groupby(sorted(tasks, key=length, reverse=True), key=length):
        left = list(group)
        for exact in (True, False):
            for t in list(left):
                title = re.compile(rf"(?<!\w){re.escape(match_text(t.title))}(?!\w)")
                details = (match_text(t.course), f"{t.due.astimezone(tz):%H:%M}") if exact else ()
                for i, line in enumerate(lines):
                    if title.search(line) and all(d in line for d in details):
                        del lines[i]
                        left.remove(t)
                        break
        waiting += left
    return sorted(waiting, key=lambda t: (t.due, t.id))


def save_brief(text: str, day: date, directory: Path | str = "briefs") -> Path:
    """Write `<directory>/YYYY-MM-DD.md`, replacing any brief already saved for that day."""
    path = Path(directory) / f"{day.isoformat()}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path

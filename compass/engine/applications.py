"""Applications (step 4.8): events folded into where each one stands, and who needs a follow-up.
Pure: dates come in, nothing is read or written."""

from __future__ import annotations

from datetime import date, timedelta

from pydantic import BaseModel

from ..models import Application, ApplicationEvent

FOLLOW_UP_DAYS = 10          # after applying, with nothing since, a nudge is due on day 10
WEEK_DAYS = 7                # "this week" is today and the six days before it
OPEN = ("saved", "applied", "interview")  # statuses that can still need a follow-up
ACTIVE = ("applied", "interview", "offer")


class ApplicationsView(BaseModel):
    """What the brief, dashboard and chat show."""

    applications: list[Application] = []
    applied_this_week: int = 0
    follow_ups: list[Application] = []   # due today or earlier, oldest first


def fold(events: list[ApplicationEvent]) -> list[Application]:
    """One `Application` per job, from its events in the order they happened. Most recent first."""
    by_job: dict[str, list[ApplicationEvent]] = {}
    for event in events:
        by_job.setdefault(event.job_id, []).append(event)
    found = []
    for rows in by_job.values():
        last = rows[-1]
        applied = next((e.happened_on for e in rows if e.status == "applied"), None)
        follow = last.follow_up_on
        if follow is None and last.status == "applied" and applied:
            follow = applied + timedelta(days=FOLLOW_UP_DAYS)
        if last.status not in OPEN:
            follow = None
        found.append(Application(
            job_id=last.job_id, company=last.company, title=last.title, url=last.url,
            status=last.status, applied_on=applied, updated_on=last.happened_on,
            follow_up_on=follow,
            resume_file=next((e.resume_file for e in reversed(rows) if e.resume_file), ""),
            cover_file=next((e.cover_file for e in reversed(rows) if e.cover_file), ""),
            note=next((e.note for e in reversed(rows) if e.note), ""), events=len(rows)))
    return sorted(found, key=lambda a: (a.updated_on, a.company, a.job_id), reverse=True)


def view(events: list[ApplicationEvent], today: date) -> ApplicationsView:
    apps = fold(events)
    week_start = today - timedelta(days=WEEK_DAYS - 1)
    return ApplicationsView(
        applications=apps,
        applied_this_week=sum(1 for a in apps if a.applied_on and week_start <= a.applied_on <= today),
        follow_ups=sorted((a for a in apps if a.follow_up_on and a.follow_up_on <= today),
                          key=lambda a: (a.follow_up_on, a.company, a.job_id)))


def refusal(current: str | None, new: str, via: str) -> str | None:
    """Why `new` can't be recorded now (`via` is "save", "apply" or "status"), or None if it can."""
    if new == "saved" and current not in (None, "saved"):
        return f"It is already {current}, so it can't go back to saved."
    if via == "save" and current == "saved":
        return "It is already saved."
    if via == "apply" and current in ("applied", "interview", "offer"):
        return (f"It is already {current}. To add a note or a follow-up date use "
                f"`compass status <job-id> {current} --note ... --follow-up YYYY-MM-DD`.")
    return None

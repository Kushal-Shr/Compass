from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel


class Task(BaseModel):
    id: str  # source-prefixed, e.g. "canvas:12345"
    title: str
    source: str
    course: str = ""
    due: datetime | None = None
    points: float = 0
    est_minutes: int = 0
    done_minutes: int = 0
    submitted: bool = False
    url: str = ""
    missing: bool = False  # was stored but not in the last fetch (set by the store, not sources)

    @property
    def remaining_minutes(self) -> int:
        return max(self.est_minutes - self.done_minutes, 0)


class Event(BaseModel):
    id: str
    title: str
    start: datetime
    end: datetime
    kind: Literal["fixed", "protected"] = "fixed"
    created_by_agent: bool = False
    all_day: bool = False  # start/end are local midnights
    busy: bool = True      # the source's free/busy flag. Free events never block time


BlockKind = Literal["fixed", "protected", "study", "break"]


class Block(BaseModel):
    start: datetime
    end: datetime
    kind: BlockKind
    title: str = ""
    task_id: str | None = None

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


class DayPlan(BaseModel):
    date: date
    blocks: list[Block]
    unplaced: list[str] = []  # task ids that did not fit


class Job(BaseModel):
    id: str  # "job:<source>:<id>", e.g. "job:greenhouse:456"
    company: str
    title: str
    source: str
    location: str = ""
    remote: bool = False
    url: str = ""
    posted_at: datetime | None = None   # None when the listing gives no date
    first_seen: datetime | None = None  # set by the store, not sources
    season: str = ""
    score: int | None = None            # fit, 0-100, from the scout agent
    screen: Literal["", "keep", "drop"] = ""  # the scout's first pass; "" means not judged
    reason: str = ""                    # why it was dropped, or why it got its score
    flags: list[str] = []    # "citizenship", "no_sponsorship", "advanced_degree": shown, never hidden
    sources: list[str] = []  # every source of a merged listing; set by dedupe, not stored
    ids: list[str] = []      # every listing merged into this one; set by dedupe, not stored


class JobFind(BaseModel):
    """A listing logged from a chat hunt: a user row, kept as it was logged."""

    id: str = ""  # a UUID, set by the store
    company: str
    title: str
    location: str
    url: str
    posted_at: datetime  # local midnight of the date the page shows
    found_at: datetime | None = None  # set by the store


STATUSES = ("saved", "applied", "interview", "offer", "rejected", "withdrawn")
Status = Literal["saved", "applied", "interview", "offer", "rejected", "withdrawn"]


class ApplicationEvent(BaseModel):
    """One step in an application: a user row (D5), never edited. The job's company, title and
    link are copied in, so the row still reads right if the listing leaves `jobs`."""

    id: str = ""  # a UUID, set by the store
    job_id: str
    company: str
    title: str
    url: str = ""
    status: Status
    happened_on: date            # a calendar date, as the user lives it (not a UTC time)
    note: str = ""
    resume_file: str = ""        # file names in resume/tailored/, no paths
    cover_file: str = ""
    follow_up_on: date | None = None
    created_at: datetime | None = None  # set by the store


class Application(BaseModel):
    """An application as it stands now, folded from its events."""

    job_id: str
    company: str
    title: str
    url: str = ""
    status: Status
    applied_on: date | None = None   # the first time it became "applied"
    updated_on: date                 # the date of the latest event
    follow_up_on: date | None = None  # a date to follow up, if one is due or set
    resume_file: str = ""
    cover_file: str = ""
    note: str = ""                   # the latest note
    events: int = 1


class Internships(BaseModel):
    """A day's internship list, as the scout and `select_daily` left it."""

    picks: list[Job] = []    # best first
    qualified: int = 0       # recent listings scoring high enough, including any past the cap
    min_score: int
    wanted: int              # fewer picks than this is worth saying
    unscored: int = 0        # recent listings Claude hasn't judged yet
    notes: list[str] = []    # what went wrong while scoring
    selected_at: datetime | None = None  # when the list was made


class JobBoard(BaseModel):
    """A company's job board to check, e.g. Greenhouse's "acme"."""
    provider: str  # "greenhouse", "lever" or "lever_eu"
    board: str
    company: str = ""
    last_checked: datetime | None = None


class Change(BaseModel):
    entity_id: str
    field: str
    old: str | None
    new: str | None
    detected_at: datetime

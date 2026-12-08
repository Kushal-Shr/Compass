"""Company job boards on Greenhouse and Lever (public APIs, no login): internships, and new-grad
roles once the search asks for them (told apart by their titles).

The boards to check come from apply links already in the `jobs` table (`board_from_url`). The
caller passes them oldest-checked first. At most `max_boards` are requested per run, with a
short pause between requests. `attempted` lists the ones requested, so the caller can mark them.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import requests
from pydantic import BaseModel

from ..engine.jobs import NEW_GRAD, title_kind
from ..models import Job, JobBoard
from .base import SourceResult
from .jobs_github import clean_url

TIMEOUT = (10, 60)           # connect, read (seconds): a large board is over 10 MB
DELAY_SECONDS = 0.2          # between boards
MAX_NO_RESPONSE = 5          # in a row: the network is down, so stop
DEFAULT_MAX_BOARDS = 150

API = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{board}/jobs",  # also EU boards
    "lever": "https://api.lever.co/v0/postings/{board}?mode=json",
    "lever_eu": "https://api.eu.lever.co/v0/postings/{board}?mode=json",
}
_GREENHOUSE_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io",
                     "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"}
_LEVER_HOSTS = {"jobs.lever.co": "lever", "jobs.eu.lever.co": "lever_eu"}
_BOARD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")  # goes into a request path


def board_from_url(url: str) -> tuple[str, str] | None:
    """(provider, board) for a Greenhouse or Lever apply link, else None."""
    parts = urlsplit(url)
    host = parts.netloc.lower()
    path = [p for p in parts.path.split("/") if p]
    if host in _GREENHOUSE_HOSTS:
        provider = "greenhouse"
        if path[:1] == ["embed"]:  # .../embed/job_app?for=<board>
            path = parse_qs(parts.query).get("for", [])
    elif host in _LEVER_HOSTS:
        provider = _LEVER_HOSTS[host]
    else:
        return None
    if not path or not _BOARD.fullmatch(path[0]):
        return None
    return provider, path[0].lower() if provider == "greenhouse" else path[0]


def is_internship(title: str) -> bool:
    return title_kind(title) == "internship"


def _greenhouse(data: Any, board: JobBoard, tz: ZoneInfo, kinds: Sequence[str]) -> list[Job]:
    jobs = []
    for item in data["jobs"]:
        title = " ".join((item.get("title") or "").split())
        url = clean_url(item.get("absolute_url") or "")
        kind = title_kind(title)
        if not (kind in kinds and url and item.get("id")):
            continue
        posted = item.get("first_published") or item.get("updated_at")
        location = ((item.get("location") or {}).get("name") or "").strip()
        jobs.append(Job(
            id=f"job:greenhouse:{item['id']}", source="greenhouse", title=title, url=url,
            flags=[NEW_GRAD] if kind == NEW_GRAD else [],
            company=board.company or item.get("company_name") or board.board,
            location=location, remote="remote" in location.casefold(),
            posted_at=datetime.fromisoformat(posted).astimezone(tz) if posted else None))
    return jobs


def _lever(data: Any, board: JobBoard, tz: ZoneInfo, kinds: Sequence[str]) -> list[Job]:
    if not isinstance(data, list):
        raise ValueError("expected a list of postings")
    jobs = []
    for item in data:
        title = " ".join((item.get("text") or "").split())
        url = clean_url(item.get("hostedUrl") or "")
        kind = title_kind(title)
        if not (kind in kinds and url and item.get("id")):
            continue
        categories = item.get("categories") or {}
        places = categories.get("allLocations") or [categories.get("location")]
        location = "; ".join(p.strip() for p in places if p)
        created = item.get("createdAt")  # milliseconds since 1970
        jobs.append(Job(
            id=f"job:lever:{item['id']}", source="lever", title=title, url=url,
            flags=[NEW_GRAD] if kind == NEW_GRAD else [],
            company=board.company or board.board, location=location,
            remote=item.get("workplaceType") == "remote" or "remote" in location.casefold(),
            posted_at=datetime.fromtimestamp(created / 1000, timezone.utc).astimezone(tz)
            if created else None))
    return jobs


class BoardStats(BaseModel):
    provider: str
    board: str
    internships: int = 0
    error: str = ""


class AtsJobsSource:
    """`fetch` returns every open internship on the boards; the date window doesn't apply.

    A board that fails is only noted in `last_stats` (a closed board returns 404). The result
    carries an error only when no board could be read. Stops early on a rate limit (429) or
    when several boards in a row don't respond.
    """

    name = "ats"

    def __init__(self, boards: Sequence[JobBoard], tz: ZoneInfo,
                 max_boards: int = DEFAULT_MAX_BOARDS, session: Any = None,
                 sleep: Callable[[float], None] = time.sleep,
                 kinds: Sequence[str] = ("internship",)):
        self._boards = list(boards)[:max_boards]
        self._kinds = tuple(kinds)
        self._tz = tz
        self._session = session or requests.Session()
        self._sleep = sleep
        self.last_stats: list[BoardStats] = []
        self.attempted: list[JobBoard] = []
        self.stopped = ""  # why the run ended before every board was tried

    def fetch(self, start: datetime, end: datetime) -> SourceResult:
        self.last_stats, self.attempted, self.stopped = [], [], ""
        jobs: dict[str, Job] = {}
        silent = 0
        for i, board in enumerate(self._boards):
            if i:
                self._sleep(DELAY_SECONDS)
            stats = BoardStats(provider=board.provider, board=board.board)
            self.last_stats.append(stats)
            self.attempted.append(board)
            try:
                url = API[board.provider].format(board=board.board)
                response = self._session.get(url, timeout=TIMEOUT)
            except (requests.Timeout, requests.ConnectionError) as exc:
                stats.error = f"no response ({type(exc).__name__})"
                silent += 1
                if silent >= MAX_NO_RESPONSE:
                    self.stopped = f"{silent} boards in a row didn't respond"
                    break
                continue
            silent = 0
            if response.status_code != 200:
                stats.error = f"HTTP {response.status_code}"
                if response.status_code == 429:
                    self.attempted.pop()  # not checked: try it first next time
                    self.stopped = "the job board asked to slow down (HTTP 429)"
                    break
                continue
            try:
                parse = _greenhouse if board.provider == "greenhouse" else _lever
                found = parse(response.json(), board, self._tz, self._kinds)
            except (ValueError, KeyError, TypeError, AttributeError):
                stats.error = "unexpected response"
                continue
            stats.internships = len(found)
            jobs.update({job.id: job for job in found})
        error = ""
        if self.last_stats and all(s.error for s in self.last_stats):
            error = f"no job board could be read ({len(self.last_stats)} tried): " \
                    f"{self.last_stats[0].error}"
        return SourceResult(source=self.name, jobs=list(jobs.values()), error=error)

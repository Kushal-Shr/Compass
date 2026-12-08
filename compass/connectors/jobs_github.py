"""Community GitHub internship lists: each repo's README table, as Jobs.

Handles HTML tables and Markdown tables (with HTML inside cells). Columns are found by header
name, so extra columns such as salary don't matter. A "↳" company means "same as the row above".
Rows marked 🔒 (closed) are skipped. The README is downloaded from the public raw URL, with no
login. List text is untrusted: only http(s) apply links are kept.

Dates have day precision: `posted_at` is local midnight of the day the list gives, either as an
age ("2d", "1mo" = 30 days) or a month and day ("Dec 03", the most recent such date).
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from typing import Any, NamedTuple
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests
from pydantic import BaseModel

from ..engine.jobs import NEW_GRAD
from ..models import Job
from .base import SourceResult

RAW_URL = "https://raw.githubusercontent.com/{repo}/HEAD/README.md"
TIMEOUT = (10, 60)  # connect, read (seconds)
RETRY_DELAY_SECONDS = 2.0
CLOSED = "🔒"
SAME_COMPANY = "↳"
_MARKERS = re.compile("🔥|🎓|🛂|🇺🇸|🔒")  # list legend symbols, not part of a title
_FLAGS = {"🇺🇸": "citizenship", "🛂": "no_sponsorship", "🎓": "advanced_degree"}

# column -> header names the lists use
_HEADERS = {
    "company": {"company"},
    "title": {"role", "position"},
    "location": {"location"},
    "link": {"application", "application/link", "apply", "posting"},
    "date": {"age", "date posted", "date"},
}
_MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), start=1)}

_HTML_TABLE = re.compile(r"<table\b.*?</table>", re.S | re.I)
_HTML_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.S | re.I)
_HTML_CELL = re.compile(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", re.S | re.I)
_MD_SEPARATOR = re.compile(r"^\|(\s*:?-+:?\s*\|)+$")
_MD_LINK = re.compile(r"\[([^\]]*)\]\((https?://[^)\s]+)\)")


class Cell(NamedTuple):
    text: str          # visible text; line breaks kept as "\n", <summary> labels dropped
    links: list[str]   # every <a href>, in order
    raw: str


class _CellParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self._in_summary = False

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "br":
            self.parts.append("\n")
        elif tag == "summary":
            self._in_summary = True
        elif tag == "a" and (href := dict(attrs).get("href")):
            self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "br":  # some lists write </br>
            self.parts.append("\n")
        elif tag == "summary":
            self._in_summary = False

    def handle_data(self, data: str) -> None:
        if not self._in_summary:
            self.parts.append(data)


def _cell(raw: str) -> Cell:
    parser = _CellParser()
    parser.feed(_MD_LINK.sub(r'<a href="\2">\1</a>', raw))
    parser.close()
    return Cell("".join(parser.parts).replace("**", ""), parser.links, raw)


def _tables(readme: str) -> Iterator[list[list[Cell]]]:
    """Every table as rows of cells, header row first."""
    for table in _HTML_TABLE.findall(readme):
        rows = [[_cell(c) for c in _HTML_CELL.findall(r)] for r in _HTML_ROW.findall(table)]
        if rows:
            yield rows
    lines = [line.strip() for line in readme.splitlines()]
    i = 0
    while i < len(lines) - 1:
        if not (lines[i].startswith("|") and _MD_SEPARATOR.match(lines[i + 1])):
            i += 1
            continue
        rows = [_split_row(lines[i])]
        i += 2
        while i < len(lines) and lines[i].startswith("|"):
            rows.append(_split_row(lines[i]))
            i += 1
        yield rows


def _split_row(line: str) -> list[Cell]:
    inner = line.removeprefix("|").removesuffix("|")
    return [_cell(c.strip().replace("\\|", "|")) for c in re.split(r"(?<!\\)\|", inner)]


def _columns(header: list[Cell]) -> dict[str, int] | None:
    names = [c.text.strip().casefold() for c in header]
    found = {key: i for key, wanted in _HEADERS.items()
             for i, name in enumerate(names) if name in wanted}
    return found if len(found) == len(_HEADERS) else None


def _clean(text: str) -> str:
    return " ".join(_MARKERS.sub(" ", text).split())


def _location(text: str) -> str:
    return "; ".join(part for line in text.split("\n") if (part := _clean(line)))


def clean_url(url: str) -> str:
    """The apply link without tracking parameters, or "" if it isn't http(s)."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    query = "&".join(p for p in parts.query.split("&")
                     if p and not p.startswith("utm_") and p != "ref=Simplify")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def parse_posted(text: str, today: date) -> date | None:
    """"2d", "3w", "1mo", "1y", "Dec 03" or "Aug 2022" (its first day). None otherwise."""
    text = text.strip().casefold()
    if m := re.fullmatch(r"(\d{1,4})\s*(d|w|mo|y)", text):
        days = int(m[1]) * {"d": 1, "w": 7, "mo": 30, "y": 365}[m[2]]
        return today - timedelta(days=days)
    if m := re.fullmatch(r"([a-z]{3})[a-z]*\.?\s+(\d{4})", text):  # a few very old rows
        month, year = _MONTHS.get(m[1]), int(m[2])
        return date(year, month, 1) if month and year >= 2000 else None
    if m := re.fullmatch(r"([a-z]{3})[a-z]*\.?\s+(\d{1,2})", text):
        if month := _MONTHS.get(m[1]):
            # No year: the latest such date that isn't in the future (a day's grace, because
            # a list may run on a later time zone).
            for year in range(today.year, today.year - 5, -1):
                try:
                    found = date(year, month, int(m[2]))
                except ValueError:
                    continue
                if found <= today + timedelta(days=1):
                    return min(found, today)
    return None


def job_id(company: str, title: str, url: str) -> str:
    digest = hashlib.sha256("\n".join((company, title, url)).encode()).hexdigest()[:16]
    return f"job:github:{digest}"


class RepoStats(BaseModel):
    repo: str
    open: int = 0
    recent: int = 0       # open and posted today or yesterday
    two_days: int = 0     # open and posted two days ago
    closed: int = 0       # marked 🔒
    unreadable: int = 0   # rows without a company, title or apply link
    undated: int = 0      # open, with a date we couldn't read
    error: str = ""


def parse_readme(readme: str, tz: ZoneInfo, today: date,
                 stats: RepoStats) -> tuple[list[Job], bool]:
    """Open listings, and whether any listings table was recognised."""
    jobs: list[Job] = []
    recognised = False
    for table in _tables(readme):
        columns = _columns(table[0])
        if columns is None:
            continue
        recognised = True
        company = ""
        for row in table[1:]:
            if len(row) != len(table[0]):
                stats.unreadable += 1
                company = ""  # can't tell whose "↳" rows follow
                continue
            cells = {key: row[i] for key, i in columns.items()}
            name = _clean(cells["company"].text)
            if name != SAME_COMPANY:
                company = name  # remembered even if this row is closed
            if any(CLOSED in c.raw for c in row):
                stats.closed += 1
                continue
            title = _clean(cells["title"].text)
            url = next((u for link in cells["link"].links if (u := clean_url(link))), "")
            if not (company and title and url):
                stats.unreadable += 1
                continue
            marked = cells["company"].raw + cells["title"].raw
            flags = sorted(flag for mark, flag in _FLAGS.items() if mark in marked)
            posted = parse_posted(cells["date"].text, today)
            location = _location(cells["location"].text)
            jobs.append(Job(
                id=job_id(company, title, url), source="github", company=company, title=title,
                location=location, remote="remote" in location.casefold(), url=url, flags=flags,
                posted_at=datetime(posted.year, posted.month, posted.day, tzinfo=tz)
                if posted else None))
    return jobs, recognised


class GitHubJobsSource:
    """`fetch` returns every open listing; the date window doesn't apply (step 2.7 filters).

    One repo failing doesn't lose the others: see `last_stats`. The result carries an error
    only when no repo could be read.
    """

    name = "github"

    def __init__(self, repos: Sequence[str], tz: ZoneInfo, now: datetime, session: Any = None,
                 sleep: Callable[[float], None] = time.sleep,
                 new_grad_repos: Sequence[str] = ()):
        self._new_grad = set(new_grad_repos)  # their listings are flagged as new-grad roles
        self._repos = [*repos, *new_grad_repos]
        self._tz = tz
        self._today = now.astimezone(tz).date()
        self._session = session or requests.Session()
        self._sleep = sleep
        self.last_stats: list[RepoStats] = []

    def _download(self, repo: str) -> str:
        url = RAW_URL.format(repo=repo)
        for attempt in (1, 2):
            try:
                response = self._session.get(url, timeout=TIMEOUT)
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt == 2:
                    raise _DownloadError(f"no response ({type(exc).__name__})") from None
            else:
                if response.status_code == 200:
                    return response.content.decode("utf-8", errors="replace")
                if response.status_code < 500 or attempt == 2:
                    raise _DownloadError(f"HTTP {response.status_code}")
            self._sleep(RETRY_DELAY_SECONDS)
        raise AssertionError("unreachable")

    def fetch(self, start: datetime, end: datetime) -> SourceResult:
        found: dict[str, Job] = {}  # the same listing on two lists is kept once
        self.last_stats = []
        for repo in self._repos:
            stats = RepoStats(repo=repo)
            self.last_stats.append(stats)
            try:
                jobs, recognised = parse_readme(self._download(repo), self._tz, self._today, stats)
            except _DownloadError as exc:
                stats.error = str(exc)
                continue
            if not recognised:
                stats.error = "no listings table found (has the format changed?)"
                continue
            for job in jobs:
                if repo in self._new_grad:
                    job = job.model_copy(update={"flags": sorted({*job.flags, NEW_GRAD})})
                stats.open += 1
                if job.posted_at is None:
                    stats.undated += 1
                else:
                    age = (self._today - job.posted_at.date()).days
                    stats.recent += age <= 1
                    stats.two_days += age == 2
                if kept := found.get(job.id):  # on another list too: keep both lists' marks
                    job = kept.model_copy(update={"flags": sorted({*kept.flags, *job.flags})})
                found[job.id] = job
        failed = [f"{s.repo}: {s.error}" for s in self.last_stats if s.error]
        error = "; ".join(failed) if failed and len(failed) == len(self._repos) else ""
        return SourceResult(source=self.name, jobs=list(found.values()), error=error)


class _DownloadError(Exception):
    pass

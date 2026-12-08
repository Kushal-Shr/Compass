"""Workflows: run a pipeline end to end and log it to `runs`.

`now` (and, optionally, a clock for the finish time) is passed in. Only entry points read the clock.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel

from .agents.llm import LLM
from .agents.scout import TARGET, Scouted, scout, select_daily
from .agents.writer import write_brief
from .config import Config, Profile, Secrets
from .connectors.base import Source, SourceResult
from .connectors.canvas import CanvasError, CanvasSource
from .connectors.gcal import GCalSource, RefreshLogin
from .connectors.job_description import public_https
from .connectors.jobs_ats import AtsJobsSource, board_from_url
from .engine.estimate import auto_estimates
from .engine.jobs import (
    already_listed, check_find, dedupe, filter_jobs, find_to_job,
)
from .engine.merge import merge_events, merge_tasks
from .engine.planner import plan_day
from .engine.warnings import Warning, check
from .engine.applications import ApplicationsView, fold, refusal
from .models import (
    Application, ApplicationEvent, Change, DayPlan, Event, Internships, Job, JobBoard, Task,
)
from .outputs.brief import BriefData, not_listed, render_template, save_brief
from .store import Store
from .views import DUE_SOON_DAYS, applications as views_applications, due_soon

FETCH_PAST_DAYS = 7    # fetch a week back, so recently overdue work is seen
FETCH_AHEAD_DAYS = 14
ERROR_MAX_CHARS = 200


def build_sources(config: Config, secrets: Secrets,
                  token_file: Path | str = "token.json") -> tuple[list[Source], list[str]]:
    """The real sources that are set up, plus a note for each one that isn't."""
    sources: list[Source] = []
    notes: list[str] = []
    if secrets.canvas_base_url and secrets.canvas_token:
        try:
            sources.append(CanvasSource(secrets.canvas_base_url,
                                        secrets.canvas_token.get_secret_value(), config.tz))
        except CanvasError as exc:
            notes.append(f"canvas not configured ({exc})")
    else:
        notes.append("canvas not configured (set CANVAS_BASE_URL and CANVAS_TOKEN in .env)")
    login = RefreshLogin.from_secrets(secrets)
    if login or Path(token_file).exists():
        sources.append(GCalSource(secrets.google_client_file, config.calendars, config.tz,
                                  token_file=token_file, login=login))
    else:
        notes.append("gcal not configured (run: compass auth google)")
    return sources, notes


def apply_estimates(store: Store) -> int:
    """Set the automatic estimate for every task without a manual override. Returns how many."""
    estimates = auto_estimates(store.get_tasks(), store.get_overrides())
    for task_id, minutes in estimates.items():
        store.set_auto_estimate(task_id, minutes)
    return len(estimates)


def _error_text(exc: BaseException) -> str:
    # Exception text from a connector could, in theory, carry a URL or header; keep it short.
    # Connectors are responsible for never putting secrets in their exceptions.
    return f"{type(exc).__name__}: {exc}"[:ERROR_MAX_CHARS]


def fetch_all(sources: Sequence[Source], start: datetime, end: datetime) -> list[SourceResult]:
    """Fetch every source in parallel threads. A source that raises becomes an error result."""
    def one(source: Source) -> SourceResult:
        try:
            result = source.fetch(start, end)
        except Exception as exc:  # noqa: BLE001 - one bad source must not stop the run
            return SourceResult(source=source.name, error=_error_text(exc))
        return result

    if not sources:
        return []
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        return list(pool.map(one, sources))


def collect_job_boards(store: Store, now: datetime) -> int:
    """Add the boards behind stored apply links to the watch list. Returns how many are new."""
    found: dict[tuple[str, str], JobBoard] = {}
    for job in store.get_jobs(datetime.min.replace(tzinfo=timezone.utc)):
        if key := board_from_url(job.url):
            found.setdefault(key, JobBoard(provider=key[0], board=key[1], company=job.company))
    return store.add_job_boards(list(found.values()), now)


def merge_job_finds(store: Store) -> int:
    """Put the chat finds among the saved listings, first seen when they were logged. Returns how
    many are new there."""
    return sum(store.upsert_job(find_to_job(find), find.found_at)
               for find in store.get_job_finds())


class LoggedFind(BaseModel):
    job: Job
    known: bool  # some source, or an earlier hunt, already had it
    added: bool  # False: an earlier hunt logged it, so no new row


def log_job_find(store: Store, company: str, title: str, location: str, url: str,
                 posted_date: str, now: datetime) -> LoggedFind:
    """Check a listing from a chat and keep it. Writes only to `job_finds` (D7). `now` is local.
    Raises ValueError for a listing that isn't acceptable."""
    find = check_find(company, title, location, url, posted_date, now)
    job = find_to_job(find)
    logged = [find_to_job(f) for f in store.get_job_finds()]
    if already_listed(job, logged):
        return LoggedFind(job=job, known=True, added=False)
    saved = store.get_jobs(datetime.min.replace(tzinfo=timezone.utc))
    known = already_listed(job, saved)
    store.add_job_find(find, now)
    return LoggedFind(job=job, known=known, added=True)


class JobsRun(BaseModel):
    results: list[SourceResult]  # the lists, then the company boards
    new: int                     # listings not seen before
    boards_known: int
    boards_checked: int
    problems: list[str] = []     # what couldn't be read, one line each
    lists_complete: bool = False  # every GitHub list was read


def fetch_jobs(github: Source, ats: Callable[[list[JobBoard]], AtsJobsSource], store: Store,
               config: Config, now: datetime) -> JobsRun:
    """Save the lists' listings, then check the company boards their links point to.

    `ats` builds the board source from the boards due for a check. A failed source adds nothing.
    """
    [listed] = fetch_all([github], now, now)
    new = store.upsert_jobs(listed.jobs, now) if listed.ok else 0
    merge_job_finds(store)  # before the boards: a chat find's link can reveal one
    collect_job_boards(store, now)
    source = ats(store.get_job_boards(limit=config.jobs.max_boards_per_run))
    [boards] = fetch_all([source], now, now)
    if boards.ok:
        new += store.upsert_jobs(boards.jobs, now)
    store.mark_boards_checked(source.attempted, now)
    problems = [f"{r.source} ({r.error})" for r in (listed, boards) if not r.ok]
    bad_lists = [s for s in getattr(github, "last_stats", []) if s.error]
    if listed.ok:  # some lists failed, not all
        problems += [f"github list {s.repo} ({s.error})" for s in bad_lists]
    if stopped := getattr(source, "stopped", ""):
        problems.append(f"company boards ({stopped})")
    return JobsRun(results=[listed, boards], new=new, boards_known=len(store.get_job_boards()),
                   boards_checked=len(source.attempted), problems=problems,
                   lists_complete=listed.ok and not bad_lists)


def scout_listings(jobs: Sequence[Job], store: Store, profile: Profile, llm: LLM,
                   progress: Callable[[str], None] = lambda _: None) -> Scouted:
    """Have the scout judge the listings it hasn't yet, saving its answers as they arrive."""
    return scout(jobs, profile, llm, save=store.save_judgements, progress=progress)


@dataclass(frozen=True)
class JobSearch:
    """What the morning run needs to find internships."""
    github: Source
    ats: Callable[[list[JobBoard]], AtsJobsSource]
    profile: Profile
    llm: LLM | None = None  # None: no Claude calls, so only already-scored listings are picked


def find_internships(search: JobSearch, store: Store, config: Config, now: datetime,
                     progress: Callable[[str], None] = lambda _: None,
                     ) -> tuple[Internships, list[str]]:
    """Fetch, filter, score, pick and save today's listings. Also returns what couldn't be fetched.

    If a source fails, its saved listings are still used. When every GitHub list was read, a
    saved list entry that's no longer on any of them has closed, so it isn't picked.
    """
    progress("Checking the internship lists and company boards (about a minute)...")
    run = fetch_jobs(search.github, search.ats, store, config, now)
    saved = store.get_jobs(datetime.min.replace(tzinfo=timezone.utc))
    if run.lists_complete:
        listed = {j.id for j in run.results[0].jobs}
        saved = [j for j in saved if j.source != "github" or j.id in listed]
    wanted = search.profile.on(now.astimezone(config.tz).date())
    recent = filter_jobs(dedupe(saved), wanted, now.astimezone(config.tz))
    notes: list[str] = []
    if search.llm is not None:
        scouted = scout_listings(recent, store, wanted, search.llm, progress)
        recent, notes = scouted.jobs, scouted.notes
    low = config.jobs.min_score
    qualified = select_daily(recent, low, target=(0, len(recent)))  # without the cap
    found = Internships(
        picks=qualified[:TARGET[1]], qualified=len(qualified), min_score=low, wanted=TARGET[0],
        unscored=sum(j.score is None and j.screen != "drop" for j in recent),
        notes=notes, selected_at=now)
    store.save_internships(now.astimezone(config.tz).date(), found)
    return found, run.problems


class Refresh(BaseModel):
    """Everything one fetch-merge-estimate-plan-warn pass produced."""
    results: list[SourceResult]
    changes: list[Change]
    tasks: list[Task]
    events: list[Event]
    plan: DayPlan
    warnings: list[Warning]
    notes: list[str] = []  # sources that weren't configured, so weren't fetched

    @property
    def errors(self) -> list[str]:
        return [f"{r.source} ({r.error})" for r in self.results if not r.ok]


def _window(now: datetime) -> tuple[datetime, datetime]:
    return now - timedelta(days=FETCH_PAST_DAYS), now + timedelta(days=FETCH_AHEAD_DAYS)


def refresh(sources: Sequence[Source], store: Store, config: Config, now: datetime,
            notes: Sequence[str] = ()) -> Refresh:
    """Fetch, merge (main thread), estimate, plan today and check warnings. Saves today's plan."""
    return _plan_day(fetch_all(sources, *_window(now)), store, config, now, notes)


def _plan_day(results: list[SourceResult], store: Store, config: Config, now: datetime,
              notes: Sequence[str]) -> Refresh:
    """Everything in `refresh` after the fetch."""
    window = _window(now)
    changes: list[Change] = []
    for r in results:
        if not r.ok:
            continue  # D3: a failed source is never merged
        changes += merge_tasks(store, r.source, r.tasks, now, window)
        merge_events(store, r.events, source=r.source)

    apply_estimates(store)
    tasks, events = store.get_tasks(), store.get_events()
    today = now.astimezone(config.tz).date()
    plan = plan_day(today, tasks, events, config, now)
    store.save_plan(plan)
    warnings = check(tasks, events, config, now)
    return Refresh(results=results, changes=changes, tasks=tasks, events=events, plan=plan,
                   warnings=warnings, notes=list(notes))


def brief_data(r: Refresh, config: Config, now: datetime,
               internships: Internships | None = None,
               job_errors: Sequence[str] = (),
               applications: ApplicationsView | None = None, notice: str = "") -> BriefData:
    return BriefData(
        date=r.plan.date, now=now, timezone=config.timezone, plan=r.plan,
        due=due_soon(r.tasks, now), changes=r.changes, warnings=r.warnings,
        errors=r.errors + list(job_errors), notes=r.notes,
        titles={t.id: t.title for t in r.tasks}, jobs=internships, applications=applications,
        notice=notice,
    )


class SourceFailed(Exception):
    """A source reported an error instead of raising it."""


class BriefCheck(BaseModel):
    day: date
    expected: list[Task]  # unsubmitted, due on `day` or in the days after it that the brief covers
    missing: list[Task]   # those the brief's due list doesn't have


def check_brief(source: Source, store: Store, config: Config, now: datetime, day: date,
                brief_dir: Path | str = "briefs",
                clock: Callable[[], datetime] | None = None) -> BriefCheck:
    """Fetch `source` again and compare it with the brief saved for `day`. Logs a `check` run.

    The window starts at midnight on `day` and ends 14 days later. That's never more than the
    brief covers, so something due just past its horizon isn't reported. Raises
    FileNotFoundError without a brief, and whatever stops the fetch.
    """
    status, errors = "failed", ""
    try:
        text = (Path(brief_dir) / f"{day.isoformat()}.md").read_text(encoding="utf-8")
        start = datetime.combine(day, time(0), tzinfo=config.tz)
        end = datetime.combine(day + timedelta(days=DUE_SOON_DAYS), time(0), tzinfo=config.tz)
        found = source.fetch(start, end)
        if not found.ok:
            raise SourceFailed(f"{found.source} ({found.error})")
        expected = sorted((t for t in found.tasks
                           if not t.submitted and t.due is not None and start <= t.due < end),
                          key=lambda t: (t.due, t.id))
        result = BriefCheck(day=day, expected=expected,
                            missing=not_listed(text, expected, config.tz))
        if result.missing:
            errors = f"{len(result.missing)} missing from the brief"
        else:
            status = "ok"
        return result
    except Exception as exc:
        errors = _error_text(exc)
        raise
    finally:
        store.log_run("check", now, clock() if clock else now, status, errors)


def morning(sources: Sequence[Source], store: Store, config: Config, now: datetime,
            brief_dir: Path | str = "briefs",
            clock: Callable[[], datetime] | None = None, notes: Sequence[str] = (),
            llm: LLM | None = None, jobs: JobSearch | None = None,
            progress: Callable[[str], None] = lambda _: None) -> Path:
    """The morning run: refresh, render the brief, save it, and log one `runs` row.

    The run is `ok`, `partial` (some source failed or wasn't configured) or `failed` (the pipeline
    itself raised; the exception is re-raised after logging). `clock` gives the finish time;
    without it, `now` is used. `notes` name sources that weren't configured.

    With `llm`, the writer agent writes the brief, falling back to the template on any LLM
    error (the run is then `partial`). Without it, the template is used.

    With `jobs`, internships are searched while the other sources are fetched. Nothing that goes
    wrong there stops the brief: it's noted, and the run is `partial`.
    """
    def finish(status: str, errors: str) -> None:
        store.log_run("morning", now, clock() if clock else now, status, errors)

    try:
        internships, job_errors = None, []
        # The other sources fetch in the background. Everything that uses the store stays here.
        with ThreadPoolExecutor(max_workers=1) as pool:
            fetching = pool.submit(fetch_all, sources, *_window(now))
            if jobs is not None:
                try:
                    internships, job_errors = find_internships(jobs, store, config, now, progress)
                except Exception as exc:  # noqa: BLE001 - the study plan matters more
                    job_errors = [f"internships ({_error_text(exc)})"]
            results = fetching.result()
        r = _plan_day(results, store, config, now, notes)
        data = brief_data(r, config, now, internships, job_errors,
                          views_applications(store, config, now),
                          jobs.profile.switch_notice(now.date()) if jobs else "")
        if llm is not None:
            progress("Writing the brief...")
        written = write_brief(data, llm) if llm is not None else None
        text = written.text if written else render_template(data)
        path = save_brief(text, r.plan.date, brief_dir)
    except Exception as exc:
        finish("failed", _error_text(exc))
        raise
    problems = data.errors + r.notes
    if internships:
        problems += [f"scout ({note})" for note in internships.notes]
    if written and written.by == "template":
        problems.append(f"writer ({written.note})")
    info = [f"writer ({written.note})"] if written and written.by == "claude" and written.note else []
    finish("partial" if problems else "ok", "; ".join(problems + info))
    return path


def company_slug(job: Job) -> str:
    """The company as it appears in tailored file names: lowercase letters and digits only."""
    return re.sub(r"[^a-z0-9]+", "", job.company.lower())[:40] or "job"


def find_tailored(folder: Path, job: Job, resume_name: str = "resume") -> tuple[str, str]:
    """The newest tailored resume PDF and cover letter PDF for this job's company in
    `folder`/tailored/ (file names, "" if none). Names are `<name>_<company>[_N].pdf`."""
    def newest(stem: str) -> str:
        pattern = re.compile(rf"{re.escape(stem)}_{company_slug(job)}(_\d+)?\.pdf")
        files = [f for f in (folder / "tailored").glob("*.pdf") if pattern.fullmatch(f.name)]
        return max(files, key=lambda f: (f.stat().st_mtime, f.name)).name if files else ""

    return newest(resume_name), newest(cover_name(resume_name))


def saved_listing(store: Store, ref: str) -> Job | None:
    """The saved listing or chat find with this ID or link. Reads only."""
    listed = store.get_jobs(datetime.min.replace(tzinfo=timezone.utc))
    return next((j for j in [*listed, *(find_to_job(f) for f in store.get_job_finds())]
                 if ref in (j.id, j.url)), None)


class ApplicationKit(BaseModel):
    """Everything a chat gets to fill one application, and nothing more."""

    job_id: str
    company: str
    title: str
    apply_link: str
    resume_file: str = ""      # full path of the tailored PDF on this computer, "" if none
    cover_letter_file: str = ""
    answers: dict[str, str] = {}


def application_kit(store: Store, ref: str, profile: Profile | None,
                    folder: Path | None) -> ApplicationKit:
    """Reads only. Raises KeyError for an unknown job and ValueError for one that mustn't be
    filled this way (LinkedIn, Indeed, or a link that isn't https)."""
    job = saved_listing(store, ref)
    if job is None:
        raise KeyError(f"No saved listing with the ID or link {ref!r}. `compass jobs` shows "
                       "them.")
    if not public_https(job.url):
        raise ValueError("This listing can't be filled this way: only https application pages, "
                         "never LinkedIn or Indeed. Apply by hand.")
    resume_file = cover_file = ""
    if folder is not None:
        found = find_tailored(folder, job, profile.resume_name if profile else "resume")
        resume_file, cover_file = (str((folder / "tailored" / f).resolve()) if f else ""
                                   for f in found)
    answers = profile.application.model_dump() if profile and profile.application else {}
    return ApplicationKit(job_id=job.id, company=job.company, title=job.title,
                          apply_link=job.url, resume_file=resume_file,
                          cover_letter_file=cover_file,
                          answers={k: v for k, v in answers.items() if v})


def kit_text(kit: ApplicationKit) -> str:
    """The kit as a file to attach to a chat that can't reach Compass."""
    lines = [f"# Application kit: {kit.company}, {kit.title}", "",
             f"- Job ID: {kit.job_id}", f"- Apply at: {kit.apply_link}",
             f"- Resume PDF: {kit.resume_file or '(none made yet)'}",
             f"- Cover letter PDF: {kit.cover_letter_file or '(none made yet)'}", "",
             "## Answers you may type", ""]
    lines += [f"- {k}: {v}" for k, v in kit.answers.items()] or ["(none set)"]
    lines += ["", "Leave every other field blank and list it. Never press the final Submit."]
    return "\n".join(lines) + "\n"


def save_kit(folder: Path, job: ApplicationKit, text: str) -> Path:
    """Write the kit into `folder`/tailored/ (git-ignored). A newer kit replaces the old one."""
    out = folder / "tailored"
    out.mkdir(parents=True, exist_ok=True)
    named = Job(id=job.job_id, source="kit", company=job.company, title=job.title,
                url=job.apply_link)
    path = out / f"{tailored_slug(named)}.kit.md"
    path.write_text(text, encoding="utf-8")
    return path


def track_application(store: Store, ref: str, status: str, now: datetime, today: date,
                      via: str = "status", happened_on: date | None = None, note: str = "",
                      resume_file: str = "", cover_file: str = "",
                      follow_up_on: date | None = None, folder: Path | None = None,
                      resume_name: str = "resume") -> Application:
    """Record one step of an application (D5: a new row, nothing edited) and return where it
    stands now. `ref` is a saved listing's ID or link, or the ID of a tracked application.
    `via` is "save", "apply" or "status". With `folder`, an apply with no files named picks up
    the tailored PDFs made for that company. Raises KeyError for an unknown job and ValueError
    for a step that can't be recorded; nothing is written then."""
    events = store.get_application_events()
    job = saved_listing(store, ref)
    if job is None:
        known = next((e for e in reversed(events) if ref in (e.job_id, e.url)), None)
        if known is None:
            raise KeyError(f"No saved listing with the ID or link {ref!r}. `compass jobs` shows "
                           "them.")
        job = Job(id=known.job_id, source="tracked", company=known.company, title=known.title,
                  url=known.url)
    mine = [a for a in fold(events) if a.job_id == job.id]
    why = refusal(mine[0].status if mine else None, status, via)
    if why:
        raise ValueError(why)
    day = happened_on or today
    if day > today:
        raise ValueError(f"{day} is in the future.")
    if follow_up_on is not None and follow_up_on < day:
        raise ValueError(f"The follow-up date {follow_up_on} is before {day}.")
    for label, name in (("resume", resume_file), ("cover letter", cover_file)):
        if name and (Path(name).name != name or folder is None
                     or not (folder / "tailored" / name).is_file()):
            raise ValueError(f"No {label} file named {name!r} in resume/tailored/.")
    if via == "apply" and folder is not None and not (resume_file and cover_file):
        found = find_tailored(folder, job, resume_name)
        resume_file, cover_file = resume_file or found[0], cover_file or found[1]
    store.add_application_event(ApplicationEvent(
        job_id=job.id, company=job.company, title=job.title, url=job.url, status=status,
        happened_on=day, note=" ".join(note.split())[:500], resume_file=resume_file,
        cover_file=cover_file, follow_up_on=follow_up_on), now)
    return next(a for a in fold(store.get_application_events()) if a.job_id == job.id)


def tailored_slug(job: Job) -> str:
    """A safe file name from the company and title, which come from web pages."""
    def part(text: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40].strip("-")
    return "-".join(p for p in (part(job.company), part(job.title)) if p) or "job"


def save_description(folder: Path, job: Job, text: str) -> Path:
    """Keep a fetched job description in `folder`/tailored/ so it can be read and reused."""
    out = folder / "tailored"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{tailored_slug(job)}.job.txt"
    path.write_text(text + "\n", encoding="utf-8")
    return path


def cover_name(resume_name: str) -> str:
    """`first_last_resume` -> `first_last_cover_letter` (the prefix of cover letter files)."""
    stem = resume_name[:-len("resume")] if resume_name.endswith("resume") else resume_name + "_"
    return stem + "cover_letter"


def save_cover(folder: Path, job: Job, text: str, resume_name: str = "resume") -> Path:
    """Write a cover letter into `folder`/tailored/ as `<name>_<company>.md`. Never overwrites."""
    out = folder / "tailored"
    out.mkdir(parents=True, exist_ok=True)
    company = company_slug(job)
    slug, n = f"{cover_name(resume_name)}_{company}", 1
    while True:
        path = out / (f"{slug}.md" if n == 1 else f"{slug}_{n}.md")
        try:
            with path.open("x", encoding="utf-8", newline="") as file:
                file.write(text)
            return path
        except FileExistsError:
            n += 1


def save_tailored(folder: Path, job: Job, tex: str, name: str = "resume") -> Path:
    """Write a tailored resume into `folder`/tailored/ as `<name>_<company>.tex`. An existing
    copy is never overwritten: a second job at the same company gets `_2`."""
    out = folder / "tailored"
    out.mkdir(parents=True, exist_ok=True)
    company = company_slug(job)
    slug, n = f"{name}_{company}", 1
    while True:
        path = out / (f"{slug}.tex" if n == 1 else f"{slug}_{n}.tex")
        try:
            with path.open("x", encoding="utf-8", newline="") as file:
                file.write(tex)
            return path
        except FileExistsError:
            n += 1

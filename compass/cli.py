"""`compass` command line. The entry point reads the clock and loads settings; nothing below does."""

from __future__ import annotations

import argparse
import difflib
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

import yaml
from pydantic import ValidationError

from .agents.demo_llm import DemoLLM
from .agents.llm import LLM, LLMError
from .agents.scout import select_daily
from .agents.cover import AGENT as COVER_AGENT, BEST_AGENT, Recipient, draft
from .agents.tailor import TailorError, tailor
from .config import Config, Profile, load_config, load_env, load_profile
from .connectors.canvas import CanvasError, CanvasSource
from .connectors.gcal import GCalError, GCalSource, RefreshLogin, google_credentials
from .connectors import resume
from .connectors.job_description import DescriptionError, fetch_description
from .connectors.jobs_ats import AtsJobsSource
from .connectors.jobs_github import GitHubJobsSource
from .connectors.base import Source
from .connectors.demo import DemoSource, demo_ats_source, demo_github_source
from .demo import (
    DEMO_DESCRIPTION, DEMO_JOB, DEMO_RESUME, DEMO_TODAY, demo_applications,
)
from .engine.jobs import dedupe, filter_jobs, group_by_age, rejection, source_stats
from .models import STATUSES, Application, Job
from .orchestrator import (
    BriefCheck, JobSearch, SourceFailed, build_sources, check_brief, fetch_jobs, find_internships,
    merge_job_finds, morning, refresh, save_cover, save_description, save_tailored, scout_listings,
    track_application, application_kit, kit_text, save_kit,
)
from .outputs.brief import FLAG_TEXT, application_summary, day_label, follow_up_line
from .outputs.cover_pdf import compile_letter
from .outputs.resume_pdf import PdfError, compile_pdf
from .store import Store
from .sync import SyncError, SyncResult, restore, save, sync
from .views import applications as applications_view
from .views import DUE_SOON_DAYS

DB_PATH = "compass.db"   # git-ignored (*.db)
DEMO_BRIEF_DIR = Path("briefs") / "demo"  # keeps demo briefs apart from real ones of the same date
DEMO_PROFILE = "profile.example.yaml"      # made-up, so --demo never reads the real profile
STARTUP_SYNC_TIMEOUT = 15  # seconds per git command: Claude Desktop is waiting for the server
LOG_SYNC_TIMEOUT = 15      # the same for the upload after logging: someone is waiting


def _demo_memory() -> Store:
    """An in-memory database for --demo, holding the made-up applications."""
    store = Store(":memory:")
    for event in demo_applications():
        store.add_application_event(event, DEMO_TODAY)
    return store


class Run(NamedTuple):
    sources: list[Source]
    store: Store
    config: Config
    now: datetime
    notes: list[str]
    demo: bool


def _setup(args: argparse.Namespace) -> Run:
    """Demo: fake data in memory at DEMO_TODAY. Real: configured sources, compass.db, the clock."""
    config = load_config()
    if args.demo:
        return Run([DemoSource()], _demo_memory(), config, DEMO_TODAY, [], True)
    sources, notes = build_sources(config, load_env())
    return Run(sources, Store(DB_PATH), config, datetime.now(config.tz), notes, False)


def _report(r) -> None:
    """Source problems go to stderr, so the brief or table on stdout stays clean."""
    for note in r.notes:
        print(f"Not configured: {note}", file=sys.stderr)
    for error in r.errors:
        print(f"Source failed: {error}", file=sys.stderr)


def _kinds_wanted(now: datetime, demo: bool) -> list[str]:
    """What the profile looks for on that day. Internships if there's no usable profile."""
    try:
        return load_profile(DEMO_PROFILE if demo else "profile.yaml").on(now.date()).kinds
    except (OSError, ValueError, yaml.YAMLError):
        return ["internship"]


def _job_sources(config: Config, now: datetime, demo: bool,
                 kinds: list[str]) -> tuple[Source, Callable[..., AtsJobsSource]]:
    """The public lists for the kinds wanted, and a builder for the source that checks company
    boards."""
    if demo:
        return demo_github_source(), demo_ats_source
    return (GitHubJobsSource(config.jobs.github_repos if "internship" in kinds else [],
                             config.tz, now,
                             new_grad_repos=config.jobs.new_grad_repos if "new_grad" in kinds
                             else []),
            lambda due: AtsJobsSource(due, config.tz, max_boards=config.jobs.max_boards_per_run,
                                      kinds=kinds))


def _job_search(run: Run, llm: LLM | None) -> tuple[JobSearch | None, list[str]]:
    """The morning run's internship search, or a note saying what to set up."""
    path = DEMO_PROFILE if run.demo else "profile.yaml"
    if not run.demo and not run.config.jobs.github_repos:
        return None, ["internships not configured (add repos under jobs.github_repos in "
                      "config.yaml)"]
    try:
        profile = load_profile(path)
    except FileNotFoundError:
        return None, [f"internships not configured (copy profile.example.yaml to {path} and "
                      "fill it in)"]
    except (ValidationError, yaml.YAMLError):  # the error text would quote the profile
        return None, [f"internships not configured ({path} is invalid: compare it with "
                      "profile.example.yaml)"]
    github, ats = _job_sources(run.config, run.now, run.demo,
                               profile.on(run.now.date()).kinds)
    # The demo's scores are made up, so it needs no account even for this step.
    return JobSearch(github, ats, profile, DemoLLM() if run.demo else llm), []


def _cmd_brief(args: argparse.Namespace) -> int:
    run = _setup(args)
    clock = lambda: datetime.now(run.config.tz)  # noqa: E731
    # The writer's spend is always logged to compass.db, even in demo mode, so the daily budget
    # holds across demo runs (the demo's own data lives in memory).
    llm = None if args.no_llm else LLM(run.config, Store(DB_PATH), clock)
    jobs, job_notes = _job_search(run, llm)
    if run.demo:
        path = morning(run.sources, run.store, run.config, run.now, brief_dir=DEMO_BRIEF_DIR,
                       llm=llm, jobs=jobs, notes=job_notes)
    else:
        path = morning(run.sources, run.store, run.config, run.now, notes=run.notes + job_notes,
                       clock=clock, llm=llm, jobs=jobs,
                       progress=lambda line: print(line, file=sys.stderr, flush=True))
    print(path.read_text(encoding="utf-8"))
    print(f"Saved to {path.resolve()}", file=sys.stderr)
    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    run = _setup(args)
    r = refresh(run.sources, run.store, run.config, run.now, run.notes)
    _report(r)
    plan, tz = r.plan, run.config.tz
    titles = {t.id: t.title for t in r.tasks}
    print(f"Plan for {plan.date:%A %Y-%m-%d}\n")
    print(f"{'Time':<13} {'Kind':<10} What")
    for b in plan.blocks:
        print(f"{b.start.astimezone(tz):%H:%M}–{b.end.astimezone(tz):%H:%M}   {b.kind:<10} {b.title}")
    study = sum(b.minutes for b in plan.blocks if b.kind == "study")
    print(f"\nStudy: {study} min (cap {run.config.planner.daily_cap_minutes})")
    if plan.unplaced:
        print(f"Didn't fit: {', '.join(titles.get(i, i) for i in plan.unplaced)}")
    return 0


def _cmd_tasks(args: argparse.Namespace) -> int:
    run = _setup(args)
    r = refresh(run.sources, run.store, run.config, run.now, run.notes)
    _report(r)
    tz = run.config.tz
    print(f"{'ID':<16} {'Due':<17} {'Est':>5} {'Done':>5} {'Left':>5}  {'Status':<10} Title")
    for t in sorted(r.tasks, key=lambda t: (t.due is None, t.due or run.now, t.id)):
        due = f"{t.due.astimezone(tz):%a %m-%d %H:%M}" if t.due else "-"
        status = "submitted" if t.submitted else "missing" if t.missing else ""
        print(f"{t.id:<16} {due:<17} {t.est_minutes:>4}m {t.done_minutes:>4}m "
              f"{t.remaining_minutes:>4}m  {status:<10} {t.title}")
    return 0


def _cmd_estimate(args: argparse.Namespace) -> int:
    """Sets a manual estimate. Real mode uses tasks already in compass.db (no fetch)."""
    run = _setup(args)
    if run.demo:
        refresh(run.sources, run.store, run.config, run.now)
    try:
        run.store.set_estimate(args.task_id, args.minutes, run.now)
    except KeyError:
        hint = "" if run.demo else " Run `compass tasks` to see task IDs."
        print(f"Error: unknown task {args.task_id}.{hint}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Error: {exc.args[0]}", file=sys.stderr)
        return 1
    where = "demo database, not saved" if run.demo else DB_PATH
    print(f"Set {args.task_id} to {args.minutes} min ({where}).")
    return 0


def _cmd_log(args: argparse.Namespace) -> int:
    """Logs time spent on a task. Real mode uses tasks already in compass.db (no fetch)."""
    run = _setup(args)
    if run.demo:
        refresh(run.sources, run.store, run.config, run.now)
    try:
        run.store.add_progress(args.task_id, args.minutes, " ".join(args.note), "cli", run.now)
    except KeyError:
        hint = "" if run.demo else " Run `compass tasks` to see task IDs."
        print(f"Error: unknown task {args.task_id}.{hint}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"Error: {exc.args[0]}", file=sys.stderr)
        return 1
    task = next(t for t in run.store.get_tasks() if t.id == args.task_id)
    where = "demo database, not saved" if run.demo else DB_PATH
    print(f"Logged {args.minutes} min on {task.id} ({where}). "
          f"{task.done_minutes} of {task.est_minutes} min done, {task.remaining_minutes} min left.",
          flush=True)
    if not run.demo and run.config.sync.repo and _share(run.config):
        print("Uploaded to the shared database.")
    return 0


def _print_check(result: BriefCheck, config: Config) -> None:
    last = result.day + timedelta(days=DUE_SOON_DAYS - 1)
    print(f"Unsubmitted assignments due {day_label(result.day)} through {day_label(last)}: "
          f"{len(result.expected)}")
    for t in result.expected:
        local = t.due.astimezone(config.tz)
        mark = "MISSING" if t in result.missing else "ok"
        course = f" ({t.course})" if t.course else ""
        print(f"  {mark:<7}  {t.title}{course} · due {day_label(local.date())} {local:%H:%M}")
    if result.missing:
        print(f"{len(result.missing)} of {len(result.expected)} are missing from the brief for "
              f"{result.day}.")
    else:
        print(f"All of them are in the brief for {result.day}.")


def _cmd_check(args: argparse.Namespace) -> int:
    """Exit 1 if the day's brief misses a Canvas assignment, or if that can't be checked."""
    config = load_config()
    with tempfile.TemporaryDirectory(prefix="compass-check-") as folder:
        if args.demo:
            # A fresh demo brief to check, kept in a temporary folder.
            source, store, now = DemoSource(), Store(":memory:"), DEMO_TODAY
            brief_dir = Path(folder)
            morning([source], store, config, now, brief_dir=brief_dir)
            clock = None
        else:
            secrets = load_env()
            if not secrets.canvas_base_url or not secrets.canvas_token:
                print("Set CANVAS_BASE_URL and CANVAS_TOKEN in .env first.", file=sys.stderr)
                return 1
            store, brief_dir = Store(DB_PATH), Path("briefs")
            clock = lambda: datetime.now(config.tz)  # noqa: E731
            now = clock()
        day = args.date or now.astimezone(config.tz).date()
        if not (brief_dir / f"{day}.md").is_file():
            print(f"There's no brief for {day} on this computer, so nothing was checked."
                  + ("" if args.demo else " Run `compass brief` first."), file=sys.stderr)
            return 1
        try:
            if not args.demo:
                source = CanvasSource(secrets.canvas_base_url,
                                      secrets.canvas_token.get_secret_value(), config.tz)
            result = check_brief(source, store, config, now, day, brief_dir, clock)
        except (CanvasError, SourceFailed) as exc:
            print(f"Check failed: {exc}", file=sys.stderr)
            return 1
    _print_check(result, config)
    return 1 if result.missing else 0


def _cmd_canvas_check(args: argparse.Namespace) -> int:
    """Counts only: no titles or names, so the output is safe to paste anywhere."""
    config, secrets = load_config(), load_env()
    if not secrets.canvas_base_url or not secrets.canvas_token:
        print("Set CANVAS_BASE_URL and CANVAS_TOKEN in .env first.", file=sys.stderr)
        return 1
    now = datetime.now(config.tz)
    try:
        source = CanvasSource(secrets.canvas_base_url, secrets.canvas_token.get_secret_value(),
                              config.tz)
        source.fetch(now, now + timedelta(days=14))
    except CanvasError as exc:
        print(f"Canvas check failed: {exc}", file=sys.stderr)
        return 1
    s = source.last_stats
    print(f"Courses: {s.courses} active" + (f" ({s.courses_skipped} skipped, no access)"
                                           if s.courses_skipped else ""))
    print(f"Assignments due in the next 14 days: {s.in_window} ({s.submitted} already submitted)")
    print(f"Other assignments seen: {s.outside_window} outside that window, {s.undated} with no due date")
    return 0


def _cmd_resume_check(args: argparse.Namespace) -> int:
    """File names and section titles only, never resume text."""
    if args.demo:
        with tempfile.TemporaryDirectory(prefix="compass-resume-") as folder:
            Path(folder, "main.tex").write_text(DEMO_RESUME, encoding="utf-8")
            return _print_resume(Path(folder))
    folder = Path("resume")
    if not any(folder.glob("**/*.tex")):
        print("Put your resume (main.tex and any files it uses) in the resume/ folder here.",
              file=sys.stderr)
        return 1
    return _print_resume(folder)


def _print_resume(folder: Path) -> int:
    try:
        files = resume.resume_files(folder)
        main = resume.main_file(folder)
        found = resume.sections(folder, main)
    except resume.ResumeError as exc:
        print(f"Resume check failed: {exc}", file=sys.stderr)
        return 1
    print(f"Files ({len(files)}): " + ", ".join(str(f) for f in files[:30])
          + (f", and {len(files) - 30} more" if len(files) > 30 else ""))
    print(f"Main file: {main}")
    print(f"Sections ({len(found)}): " + (", ".join(found) or "none found"))
    return 0 if found else 1


class JobInputs(NamedTuple):
    job: Job
    description: str
    resume_tex: str
    profile: Profile | None
    llm: LLM | DemoLLM


def _job_inputs(args: argparse.Namespace, config: Config, folder: Path,
                command: str) -> JobInputs | None:
    """What `tailor` and `cover` both need: the job, its description (a file or the job's page),
    the resume's main file, the profile if there is one, and a way to ask Claude. Prints why and
    returns None when something is missing."""
    if args.demo:
        return JobInputs(DEMO_JOB, DEMO_DESCRIPTION, DEMO_RESUME, load_profile(DEMO_PROFILE),
                         DemoLLM())
    if not args.job_id:
        print(f"Usage: compass {command} <job-id or link> [--description job.txt] (the job ID is "
              "shown by `compass jobs`; without --description the job's page is read).",
              file=sys.stderr)
        return None
    try:
        description = (Path(args.description).read_text(encoding="utf-8")
                       if args.description else None)
        main = folder / resume.main_file(folder)
        with main.open(encoding="utf-8", newline="") as file:
            original = file.read()
    except (OSError, UnicodeError, resume.ResumeError) as exc:
        print(f"Couldn't read the input: {exc}", file=sys.stderr)
        return None
    store = Store(DB_PATH)
    merge_job_finds(store)
    saved = store.get_jobs(datetime.min.replace(tzinfo=timezone.utc))
    job = next((j for j in saved if args.job_id in (j.id, j.url)), None)
    if job is None:
        print(f"No saved listing with the ID or link {args.job_id!r}. `compass jobs` shows "
              "them.", file=sys.stderr)
        return None
    if description is None:
        print(f"Reading the job page at {urlsplit(job.url).hostname}...", file=sys.stderr)
        try:
            description = fetch_description(job.url)
        except DescriptionError as exc:
            print(exc, file=sys.stderr)
            return None
        kept = save_description(folder, job, description)
        print(f"Read {len(description)} characters, saved as {kept}. It starts:\n"
              + textwrap.indent(textwrap.shorten(description, 300), "  "), file=sys.stderr)
    try:
        profile = load_profile("profile.yaml")
    except (OSError, ValueError, yaml.YAMLError):
        profile = None
    return JobInputs(job, description, original, profile,
                     LLM(config, store, lambda: datetime.now(config.tz)))


def _cmd_tailor(args: argparse.Namespace) -> int:
    """A copy of the resume aimed at one job. This calls Claude (not with --demo)."""
    folder = Path("resume")
    inputs = _job_inputs(args, load_config(), folder, "tailor")
    if inputs is None:
        return 1
    job, description, original, profile, llm = inputs
    if not args.demo:
        print("Asking Claude for edits (this can take a minute)...", file=sys.stderr)
    try:
        result = tailor(job, description, original, profile, llm)
    except (TailorError, LLMError) as exc:
        print(f"Tailoring failed, nothing written: {exc}", file=sys.stderr)
        return 1
    print(f"{job.company}: {job.title}")
    for heading, lines in (("Changes", result.changes), ("Refused", result.reverted)):
        print(f"\n## {heading} ({len(lines)})")
        for line in lines:
            print(f"- {line}")
    diff = list(difflib.unified_diff(original.splitlines(), result.tex.splitlines(),
                                     "your resume", "tailored", n=0, lineterm=""))
    if diff:
        print("\n## Diff\n" + "\n".join(diff))
    else:
        print("\nThe copy would be the same as your resume.")
    if args.demo or args.dry_run:
        print("\nNothing written" + (" (demo)." if args.demo else " (dry run)."))
        if args.pdf:
            print("--pdf needs a written copy, so no PDF was made.")
        return 0
    path = save_tailored(folder, job, result.tex, profile.resume_name if profile else "resume")
    print(f"\nWrote {path}. Read it before you use it.")
    return _make_pdf(path) if args.pdf else 0


def _cmd_cover(args: argparse.Namespace) -> int:
    """A cover letter draft for one job. This calls Claude (not with --demo)."""
    folder = Path("resume")
    config = load_config()
    inputs = _job_inputs(args, config, folder, "cover")
    if inputs is None:
        return 1
    job, description, original, profile, llm = inputs
    if profile is not None:  # the season as it is today
        profile = profile.on(DEMO_TODAY.date() if args.demo else datetime.now(config.tz).date())
    if profile is None:
        print("A cover letter needs profile.yaml (your skills and experience).", file=sys.stderr)
        return 1
    if not args.demo:
        print(f"Asking Claude for a draft ({config.models[BEST_AGENT if args.best else COVER_AGENT]}"
              "; this can take a minute)...", file=sys.stderr)
    stories = ""
    if not args.demo:
        try:
            stories = (folder / "stories.md").read_text(encoding="utf-8")
        except FileNotFoundError:
            print("No resume/stories.md, so the letter has no personal stories. Add true ones "
                  "there for a more personal letter.", file=sys.stderr)
        except (OSError, UnicodeError) as exc:
            print(f"Couldn't read resume/stories.md: {exc}", file=sys.stderr)
            return 1
    try:
        today = DEMO_TODAY.date() if args.demo else datetime.now(config.tz).date()
        to = [p.strip() for p in (args.to or "").split(",", 1)] + [""]
        recipient = Recipient(to[0], to[1], args.to_email or "",
                              tuple(a.strip() for a in (args.address or "").split(";")
                                    if a.strip()))
        cover = draft(job, description, original, profile, llm, best=args.best, stories=stories,
                      today=today, recipient=recipient)
    except (TailorError, LLMError) as exc:
        print(f"The draft failed, nothing written: {exc}", file=sys.stderr)
        return 1
    print(f"{job.company}: {job.title}\n\n{cover.text}")
    print(f"{cover.words} words.")
    if cover.rewritten_for:
        print("The first draft had problems, so Claude was asked again: "
              + " ".join(cover.rewritten_for))
    if cover.flags:
        print(f"\n## Check before you use it ({len(cover.flags)})")
        for flag in cover.flags:
            print(f"- {flag}")
    if not recipient.name:
        print("\nAddressed to the hiring team. If the posting names a person, run again with "
              "--to \"Name, Title\".")
    print("\nCode checks numbers and names only. Read every sentence: each claim has to be true.")
    if args.demo or args.dry_run:
        print("\nNothing written" + (" (demo)." if args.demo else " (dry run)."))
        if args.pdf:
            print("--pdf needs a written letter, so no PDF was made.")
        return 0
    path = save_cover(folder, job, cover.text, profile.resume_name)
    print(f"\nWrote {path}.")
    return _make_pdf(path, original) if args.pdf else 0


def _make_pdf(source: Path, resume_tex: str = "") -> int:
    """Compile one tailored resume (`.tex`) or cover letter (`.md`, in the resume's look).
    The source file stays whatever happens."""
    print("Compiling the PDF (the first run can take a while)...", file=sys.stderr)
    try:
        made = compile_letter(source, resume_tex) if source.suffix == ".md" else compile_pdf(source)
    except PdfError as exc:
        print(f"No PDF made. The .tex is kept as it was.\n{exc}", file=sys.stderr)
        return 1
    print(f"Wrote {made.pdf}" + (f" ({made.pages} page{'s' * (made.pages != 1)})." if made.pages
                                 else "."))
    if made.pages > 1:
        print(f"Warning: it is {made.pages} pages long. A resume should fit on one page.",
              file=sys.stderr)
    return 0


def _cmd_pdf(args: argparse.Namespace) -> int:
    """A PDF of a tailored resume (.tex) or cover letter (.md) already in resume/tailored/, for
    example after you edited it."""
    source, folder = Path(args.file).resolve(), Path("resume/tailored").resolve()
    if source.parent != folder or source.suffix not in (".tex", ".md"):
        print("Give a .tex or .md file inside resume/tailored/.", file=sys.stderr)
        return 1
    if source.suffix == ".tex":
        return _make_pdf(source)
    try:
        main = Path("resume") / resume.main_file(Path("resume"))
        with main.open(encoding="utf-8", newline="") as file:
            return _make_pdf(source, file.read())
    except (OSError, UnicodeError, resume.ResumeError) as exc:
        print(f"Couldn't read the main resume: {exc}", file=sys.stderr)
        return 1


def _cmd_jobs_check(args: argparse.Namespace) -> int:
    """Counts per source. Reads public pages and APIs (no login, `.env` not loaded).

    Real mode saves the listings and the company boards to compass.db, which is how the board
    watch list builds up. Demo mode keeps them in memory.
    """
    config = load_config()
    if args.demo:
        now, store = DEMO_TODAY, Store(":memory:")
    elif config.jobs.github_repos:
        now, store = datetime.now(config.tz), Store(DB_PATH)
    else:
        print("Add repos under jobs.github_repos in config.yaml first.", file=sys.stderr)
        return 1
    github, ats = _job_sources(config, now, args.demo, _kinds_wanted(now, args.demo))
    used: list[AtsJobsSource] = []  # kept for its per-board counts

    def boards(due):
        used.append(ats(due))
        return used[0]

    run = fetch_jobs(github, boards, store, config, now)
    today = now.date()

    def ages(jobs) -> tuple[int, int]:
        days = [(today - j.posted_at.astimezone(config.tz).date()).days for j in jobs if j.posted_at]
        return sum(d <= 1 for d in days), sum(d == 2 for d in days)

    print(f"{'List':<40} {'Open':>5} {'0-1 days':>9} {'2 days':>7} {'Closed':>7} {'Unread':>7}")
    for s in github.last_stats:
        if s.error:
            print(f"{s.repo:<40} failed: {s.error}")
            continue
        print(f"{s.repo:<40} {s.open:>5} {s.recent:>9} {s.two_days:>7} {s.closed:>7} "
              f"{s.unreadable:>7}")

    source, found = used[0], run.results[1].jobs
    print(f"\n{'Company boards':<16} {'Checked':>8} {'Failed':>7} {'Internships':>12} "
          f"{'0-1 days':>9} {'2 days':>7}")
    for label, providers, job_source in (("Greenhouse", ("greenhouse",), "greenhouse"),
                                         ("Lever", ("lever", "lever_eu"), "lever")):
        checked = [s for s in source.last_stats if s.provider in providers]
        jobs = [j for j in found if j.source == job_source]
        recent, two = ages(jobs)
        print(f"{label:<16} {len(checked):>8} {sum(bool(s.error) for s in checked):>7} "
              f"{len(jobs):>12} {recent:>9} {two:>7}")
    print(f"Checked {run.boards_checked} of {run.boards_known} known boards "
          f"(up to {config.jobs.max_boards_per_run} a run, longest unchecked first).")
    if failures := Counter(s.error for s in source.last_stats if s.error):
        print("Board failures: " + ", ".join(f"{n} x {e}" for e, n in failures.most_common()))
    if source.stopped:
        print(f"Stopped early: {source.stopped}.")

    listed = run.results[0].jobs + found
    where = "demo database, not saved" if args.demo else DB_PATH
    print(f"\n{len(listed)} listings read, {ages(listed)[0]} posted today or yesterday, "
          f"{run.new} new to Compass ({where}). The same job from two sources counts twice "
          "until step 2.7.")
    failed = any(s.error for s in github.last_stats) or any(not r.ok for r in run.results)
    return 1 if failed or source.stopped else 0


def _hours(text: str) -> int:
    """"48h" or "3d", as hours."""
    value = text.strip().lower()
    if len(value) < 2 or value[-1] not in "hd" or not value[:-1].isdigit() or int(value[:-1]) < 1:
        raise argparse.ArgumentTypeError(f"use hours or days, such as 48h or 3d, not {text!r}")
    return int(value[:-1]) * (24 if value[-1] == "d" else 1)


def _print_job(job: Job, config: Config, head: str = "", reason: str = "") -> None:
    posted = job.posted_at.astimezone(config.tz)
    flags = "".join(f"  [{FLAG_TEXT.get(f, f)}]" for f in job.flags)
    print(f"\n{head}{job.company}: {job.title}{flags}")
    if reason:
        print(f"  {reason}")
    print(f"  {job.location or 'Remote'} · posted {posted:%a %b} {posted.day} · "
          f"{', '.join(job.sources)}")
    print(f"  {job.url}")
    print(f"  id: {job.id}")


def _show_scored(jobs: list[Job], store: Store, profile: Profile, config: Config,
                 now: datetime, args: argparse.Namespace) -> int:
    """Has the scout judge what it hasn't yet (this calls Claude), then prints the best."""
    llm = DemoLLM() if args.demo else LLM(config, store, lambda: datetime.now(config.tz))
    def progress(line: str) -> None:
        if not args.demo:  # the demo answers at once
            print(line, file=sys.stderr, flush=True)

    found = scout_listings(jobs, store, profile, llm, progress)
    for note in found.notes:
        print(f"Scout: {note}", file=sys.stderr)
    if args.demo:
        print("Demo scores are made up. Claude isn't called.")
    else:
        spent = store.llm_cost_since(now, ("scout_filter", "scout"))
        print(f"Claude screened {found.screened} and scored {found.scored} listings in this run "
              f"(${spent:.3f}).")

    low = config.jobs.min_score
    qualified = select_daily(found.jobs, low, target=(0, len(found.jobs)))  # without the cap
    picks = select_daily(found.jobs, low)
    print(f"\n## Best matches: {len(picks)} of {len(qualified)} scoring {low} or higher")
    for job in picks:
        _print_job(job, config, head=f"{job.score}  ", reason=job.reason)

    below = sorted((j for j in found.jobs if j.score is not None and j.score < low),
                   key=lambda j: (-j.score, j.company.lower(), j.title))
    dropped = sorted((j for j in found.jobs if j.score is None and j.screen == "drop"),
                     key=lambda j: (j.company.lower(), j.title))
    unjudged = sum(j.score is None and j.screen != "drop" for j in found.jobs)
    if args.all:
        rest = qualified[len(picks):]
        for title, group in ((f"Also {low} or higher", rest), (f"Below {low}", below),
                             ("Dropped by the first pass", dropped)):
            if group:
                print(f"\n## {title} ({len(group)})")
                for job in group:
                    score = "-" if job.score is None else job.score
                    print(f"{score:>3}  {job.company}: {job.title}\n     {job.reason}")
    if not args.all:
        print(f"\nNot shown above: {len(below)} below {low}, {len(dropped)} dropped by the first "
              "pass" + (" (--all lists them)." if below or dropped else "."))
    if unjudged:
        print(f"Not judged yet: {unjudged}. Run the command again to retry them.")
    return 1 if found.notes else 0


def _cmd_jobs(args: argparse.Namespace) -> int:
    """The filtered list from saved listings. `compass jobs-check` refreshes them."""
    if args.all and not args.scored:
        print("--all goes with --scored.", file=sys.stderr)
        return 1
    config = load_config()
    if args.demo:
        now, store = DEMO_TODAY, Store(":memory:")
        fetch_jobs(demo_github_source(), demo_ats_source, store, config, now)
    else:
        now, store = datetime.now(config.tz), Store(DB_PATH)
    try:
        profile = load_profile(DEMO_PROFILE if args.demo else "profile.yaml").on(now.date())
    except FileNotFoundError:
        print("profile.yaml not found. Copy profile.example.yaml to profile.yaml and fill it in.",
              file=sys.stderr)
        return 1
    merge_job_finds(store)
    saved = store.get_jobs(datetime.min.replace(tzinfo=timezone.utc))
    if not saved:
        print("No listings saved yet. Run `compass jobs-check` first.", file=sys.stderr)
        return 1
    unique = dedupe(saved)
    jobs = filter_jobs(unique, profile, now, args.since)
    window = f"{args.since} h" if args.since % 24 or args.since == 48 else f"{args.since // 24} d"
    wanted = profile.active(now.date()).describe()
    print(f"{len(jobs)} listings: US or US-remote, {wanted}, posted within {window}. "
          f"From {len(saved)} saved, {len(unique)} after removing duplicates.")
    left_out = Counter(rejection(j, profile, now, args.since) for j in unique)
    unknown = left_out["unknown location"]
    print(f"Left out of those recent enough: {left_out['location']} outside the US, "
          f"{unknown} with an unrecognised location, {left_out['season']} for another season.")
    if args.scored:
        return _show_scored(jobs, store, profile, config, now, args)
    for label, group in group_by_age(jobs, now).items():
        print(f"\n## {label[0].upper() + label[1:]} ({len(group)})")
        for job in group:
            _print_job(job, config)
    return 0


def _days(text: str) -> int:
    if not text.isdecimal() or not 1 <= int(text) <= 365:
        raise argparse.ArgumentTypeError(f"days is a number from 1 to 365, not {text!r}")
    return int(text)


def _cmd_jobs_stats(args: argparse.Namespace) -> int:
    """What each source added, from the saved listings and daily lists. Fetches nothing."""
    config = load_config()
    if args.demo:
        now, store = DEMO_TODAY, _demo_store(config)
    else:
        now, store = datetime.now(config.tz), Store(DB_PATH)
    merge_job_finds(store)
    saved = store.get_jobs(datetime.min.replace(tzinfo=timezone.utc))
    if not saved:
        print("No listings saved yet. Run `compass jobs-check` first.", file=sys.stderr)
        return 1
    local = now.astimezone(config.tz)
    since = local.date() - timedelta(days=args.days)
    lists = store.get_internship_lists(since)
    found = source_stats(saved, list(lists.values()), local, args.days)

    span = "day" if args.days == 1 else f"{args.days} days"
    print(f"Jobs posted in the last {span}: {found.jobs} after merging duplicates.")
    if lists:
        print(f"Daily lists saved since {day_label(since)}: {len(lists)}, holding "
              f"{found.listed} of these jobs.")
    else:
        print(f"No daily list saved since {day_label(since)}, so the list columns are empty.")
    if found.undated:
        print(f"Not counted: {found.undated} saved jobs with no posting date.")
    if found.sources:
        print(f"\n{'':<12}{'All jobs':^18}{'On a daily list':^22}".rstrip())
        print(f"{'Source':<12}{'Found':>7}{'Only here':>11}{'Found':>10}{'Only here':>12}")
        for row in found.sources:
            print(f"{row.source:<12}{row.found:>7}{row.only:>11}{row.listed:>10}"
                  f"{row.only_listed:>12}")
        print("\nA job two sources had counts for both, and is \"only here\" for neither.")
    return 0


def _cmd_auth(args: argparse.Namespace) -> int:
    secrets = load_env()
    try:
        google_credentials(secrets.google_client_file, interactive=True,
                           open_browser=not args.no_browser)
    except GCalError as exc:
        print(f"Google sign-in failed: {exc}", file=sys.stderr)
        return 1
    print("Signed in to Google (calendar read-only). Saved token.json.")
    return 0


def _cmd_gcal_check(args: argparse.Namespace) -> int:
    """Counts per day only: no titles, so the output is safe to paste anywhere."""
    config, secrets = load_config(), load_env()
    now = datetime.now(config.tz)
    today = now.date()
    start = datetime.combine(today, datetime.min.time(), tzinfo=config.tz)
    end = start + timedelta(days=15)
    try:
        source = GCalSource(secrets.google_client_file, config.calendars, config.tz,
                            login=RefreshLogin.from_secrets(secrets))
        events = source.fetch(start, end).events
    except GCalError as exc:
        print(f"Google Calendar check failed: {exc}", file=sys.stderr)
        return 1
    s = source.last_stats
    print(f"Calendars: {s.calendars}. Events kept: {s.kept} "
          f"({s.all_day} all-day, {s.free} marked free).")
    print(f"Dropped: {s.declined} declined, {s.cancelled} cancelled, "
          f"{s.skipped_type} working-location, {s.duplicates} duplicates.")
    for i in range(15):
        day = today + timedelta(days=i)
        day_start = datetime.combine(day, datetime.min.time(), tzinfo=config.tz)
        day_end = day_start + timedelta(days=1)
        on_day = [e for e in events if e.start < day_end and e.end > day_start]
        timed = sum(not e.all_day for e in on_day)
        extra = [f"{n} {label}" for n, label in (
            (sum(e.all_day for e in on_day), "all-day"),
            (sum(not e.busy for e in on_day), "free")) if n]
        print(f"  {day:%a %b %d}: {timed} timed" + (f" (+ {', '.join(extra)})" if extra else ""))
    return 0


def _cmd_llm_check(args: argparse.Namespace) -> int:
    """One tiny call as the writer agent. Prints the model and token counts, never the prompt."""
    config = load_config()
    llm = LLM(config, Store(DB_PATH), clock=lambda: datetime.now(config.tz))
    try:
        reply = llm.call("writer", "This is a connectivity check. Reply with exactly: ok", "ping",
                         cache_system=False, max_tokens=1024)
    except LLMError as exc:
        print(f"Claude check failed: {exc}", file=sys.stderr)
        return 1
    u = llm.last_usage
    print(f"Model: {u.model}. Reply: {reply.strip()[:20]!r}")
    print(f"Tokens: {u.input_tokens} in, {u.output_tokens} out. Cost: ${u.cost:.6f} (logged to llm_calls)")
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    """Runs the MCP server over stdio. Stdout is the protocol, so messages go to stderr."""
    if args.dir:
        # Claude Desktop doesn't set a working directory, and Compass's files are relative.
        try:
            os.chdir(args.dir)
        except OSError:
            print(f"Error: {args.dir} is not a folder Compass can open.", file=sys.stderr)
            return 1
    config = load_config()
    from .mcp.server import build_server  # imported here: only this command needs the MCP SDK

    share = None
    if args.demo:
        # Fake data in memory, planned at DEMO_TODAY, so there's a plan to serve.
        store, clock = _demo_memory(), lambda: DEMO_TODAY
        refresh([DemoSource()], store, config, DEMO_TODAY)
        fetch_jobs(demo_github_source(), demo_ats_source, store, config, DEMO_TODAY)
    else:
        # Reads what `compass brief` saved. No sources, so .env is never loaded here.
        store, clock = Store(DB_PATH), lambda: datetime.now(config.tz)
        _pull_if_stale(store, config, clock())
        if config.sync.repo:
            share = lambda: _share(config)  # noqa: E731
    build_server(store, config, clock, share, _hunt_profile(args.demo),
                 resume_folder=None if args.demo else Path("resume")).run()
    return 0


def _hunt_profile(demo: bool) -> Profile | None:
    """For the internship hunt tool. Without one, the other tools still work."""
    try:
        return load_profile(DEMO_PROFILE if demo else "profile.yaml")
    except FileNotFoundError:
        print("No profile.yaml, so the internship hunt tool is off.", file=sys.stderr)
    except (ValidationError, yaml.YAMLError):  # the error text would quote the profile
        print("profile.yaml is invalid, so the internship hunt tool is off.", file=sys.stderr)
    return None


def _share(config: Config) -> bool:
    """Upload what was just logged. A failure is explained on stderr, and the entry stays here."""
    try:
        sync(config.sync.repo, DB_PATH, timeout=LOG_SYNC_TIMEOUT)
    except (SyncError, sqlite3.Error, OSError) as exc:
        print(f"Saved on this laptop, but not uploaded: {exc} It uploads with the next log or "
              "`compass sync`.", file=sys.stderr)
        return False
    return True


def _pull_if_stale(store: Store, config: Config, now: datetime) -> None:
    """With no plan saved for today, fetch the shared database. Never stops the server."""
    if not config.sync.repo or store.get_plan(now.astimezone(config.tz).date()) is not None:
        return
    try:
        sync(config.sync.repo, DB_PATH, push=False, timeout=STARTUP_SYNC_TIMEOUT)
    except (SyncError, sqlite3.Error, OSError) as exc:
        print(f"Sync skipped: {exc}", file=sys.stderr)


def _sync_message(result: SyncResult) -> str:
    if result.outcome == "created":
        return "Created the shared database from the one on this laptop."
    if result.outcome == "pushed":
        return (f"Shared {result.pushed} new entries from this laptop, and updated the local "
                "database.")
    if result.outcome == "no_state":
        return "There's no shared database yet, so nothing changed."
    unsent = (f" {result.unsent} entries are only on this laptop: run `compass sync` to share "
              "them." if result.unsent else "")
    return "Updated the local database from the shared one." + unsent


def _demo_repo(folder: Path) -> str:
    repo = folder / "shared.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(repo)], check=True,
                   capture_output=True)
    return str(repo)


def _demo_sync(config: Config, pull_only: bool) -> None:
    """A pretend shared repo in a temporary folder: create it, log some time, sync again."""
    with tempfile.TemporaryDirectory(prefix="compass-demo-") as folder:
        repo, db = _demo_repo(Path(folder)), str(Path(folder) / "laptop.db")
        with Store(db) as store:
            refresh([DemoSource()], store, config, DEMO_TODAY)
        print(_sync_message(sync(repo, db)))
        with Store(db) as store:
            store.add_progress("demo:110", 45, "demo", "cli", DEMO_TODAY)
        print("Logged 45 min on demo:110.")
        print(_sync_message(sync(repo, db, push=not pull_only)))


def _cmd_sync(args: argparse.Namespace) -> int:
    config = load_config()
    try:
        if args.demo:
            _demo_sync(config, args.pull_only)
            return 0
        if not config.sync.repo:
            print("Set sync.repo in config.yaml to your private state repo.", file=sys.stderr)
            return 1
        print(_sync_message(sync(config.sync.repo, DB_PATH, push=not args.pull_only)))
    except (SyncError, sqlite3.Error) as exc:
        print(f"Sync failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _demo_state(config: Config) -> None:
    """One scheduled run on fake data against a temporary repo, and the next one's restore."""
    with tempfile.TemporaryDirectory(prefix="compass-demo-") as folder:
        root = Path(folder)
        repo, db = _demo_repo(root), root / "run.db"
        with Store(str(db)) as store:
            brief = morning([DemoSource()], store, config, DEMO_TODAY, brief_dir=root / "briefs")
        save(repo, db, {f"briefs/{brief.name}": brief}, with_db=True)
        print("Saved the demo database and brief to a temporary repo.")
        restore(repo, root / "next.db")
        print("Restored the database, as the next run would.")


def _cmd_state(args: argparse.Namespace) -> int:
    """The scheduled run's two ends. Its logs are public, so this prints no personal data."""
    config = load_config()
    try:
        if args.demo:
            _demo_state(config)
            return 0
        if not config.sync.repo:
            print("Set sync.repo in config.yaml to your private state repo.", file=sys.stderr)
            return 1
        if args.action == "restore":
            found = restore(config.sync.repo, DB_PATH)
            print("Restored the shared database." if found
                  else "No shared database yet: starting fresh.")
            return 0
        brief = Path("briefs") / f"{datetime.now(config.tz).date().isoformat()}.md"
        written = brief.is_file()
        files = {f"briefs/{brief.name}": brief} if written else {}
        if args.log and Path(args.log).is_file():
            files["logs/last-run.log"] = Path(args.log)
        saved = save(config.sync.repo, DB_PATH, files, with_db=written)
        if not written:
            where = ("See logs/last-run.log in the state repo." if saved and files
                     else "Nothing could be saved to the state repo.")
            print(f"No brief was written for today. {where}", file=sys.stderr)
            return 1
        with Store(DB_PATH) as store:
            status = store.last_run_status("morning") or "unknown"
        print(f"Saved the database and today's brief. Run status: {status}.")
    except (SyncError, sqlite3.Error) as exc:
        print(f"State {args.action} failed: {exc}", file=sys.stderr)
        return 1
    return 0


def _demo_store(config: Config) -> Store:
    """The morning run on fake data, in memory: a plan and an internship list to show."""
    run = Run([DemoSource()], _demo_memory(), config, DEMO_TODAY, [], True)
    refresh(run.sources, run.store, config, run.now)
    jobs, _ = _job_search(run, None)
    if jobs is not None:
        find_internships(jobs, run.store, config, run.now)
    return run.store


def _cmd_dashboard(args: argparse.Namespace) -> int:
    """Serves the local dashboard until Ctrl+C. It only reads what's saved."""
    config = load_config()
    from .outputs import dashboard  # imported here: only this command needs the web server

    if args.demo:
        open_store, clock = (lambda: _demo_store(config)), (lambda: DEMO_TODAY)
    else:
        # Reads what `compass brief` saved. No sources, so .env is never loaded here.
        open_store, clock = (lambda: Store(DB_PATH)), (lambda: datetime.now(config.tz))
    with socket.socket() as probe:  # say so plainly, before printing a URL that won't work
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((dashboard.HOST, args.port))
        except OSError:
            print(f"Port {args.port} is in use. Is the dashboard already running? "
                  "Pick another with --port.", file=sys.stderr)
            return 1
    print(f"Compass dashboard: http://{dashboard.HOST}:{args.port}/  (Ctrl+C stops it)",
          flush=True)
    try:
        dashboard.serve(dashboard.build_app(open_store, config, clock), args.port)
    except KeyboardInterrupt:
        pass
    return 0


def _date_arg(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"a date as YYYY-MM-DD, not {text!r}") from None


def _application_line(a: Application) -> str:
    parts = [f"applied {day_label(a.applied_on)}" if a.applied_on else
             f"{a.status} {day_label(a.updated_on)}"]
    if a.follow_up_on:
        parts.append(f"follow up {day_label(a.follow_up_on)}")
    parts += [f for f in (a.resume_file, a.cover_file) if f]
    return " · ".join(parts) + (f'\n      "{a.note}"' if a.note else "")


def _cmd_track(args: argparse.Namespace) -> int:
    """`save`, `apply` and `status`: record one step of an application. Nothing is submitted."""
    config = load_config()
    via = args.command
    status = {"save": "saved", "apply": "applied"}.get(via) or args.status
    if args.demo:
        store, now = _demo_memory(), DEMO_TODAY
        store.upsert_job(DEMO_JOB, now)
        ref = args.job_id or DEMO_JOB.id
    else:
        store, now = Store(DB_PATH), datetime.now(config.tz)
        ref = args.job_id
        if not ref:
            print(f"Usage: compass {via} <job-id or link> (`compass jobs` shows the IDs).",
                  file=sys.stderr)
            return 1
    try:
        name = load_profile(DEMO_PROFILE if args.demo else "profile.yaml").resume_name
    except (OSError, ValueError, yaml.YAMLError):
        name = "resume"
    try:
        app = track_application(
            store, ref, status, now, now.date(), via=via, note=" ".join(args.note or []),
            happened_on=getattr(args, "date", None),
            follow_up_on=getattr(args, "follow_up", None),
            resume_file=getattr(args, "resume", None) or "",
            cover_file=getattr(args, "cover", None) or "",
            folder=None if args.demo else Path("resume"), resume_name=name)
    except (KeyError, ValueError) as exc:
        print(f"Nothing recorded. {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 1
    print(f"{app.status.capitalize()}: {app.company} — {app.title}\n  {_application_line(app)}")
    if args.demo:
        print("Nothing kept (demo).")
    elif config.sync.repo:
        print("Run `compass sync` for the morning brief on GitHub to see it.")
    return 0


def _cmd_kit(args: argparse.Namespace) -> int:
    """The application kit as a file, for a chat that can't reach Compass. Submits nothing."""
    config = load_config()
    if args.demo:
        store = _demo_memory()
        store.upsert_job(DEMO_JOB, DEMO_TODAY)
        ref = args.job_id or DEMO_JOB.id
    else:
        store, ref = Store(DB_PATH), args.job_id
        if not ref:
            print("Usage: compass kit <job-id or link> (`compass jobs` shows the IDs).",
                  file=sys.stderr)
            return 1
    try:
        profile = load_profile(DEMO_PROFILE if args.demo else "profile.yaml")
    except (OSError, ValueError, yaml.YAMLError):
        profile = None
    try:
        kit = application_kit(store, ref, profile, None if args.demo else Path("resume"))
    except (KeyError, ValueError) as exc:
        print(exc.args[0], file=sys.stderr)
        return 1
    text = kit_text(kit)
    print(text)
    if not kit.answers:
        print("No answers set: add an `application:` section to profile.yaml (see "
              "profile.example.yaml).", file=sys.stderr)
    if args.demo:
        print("Nothing written (demo).")
        return 0
    print(f"Wrote {save_kit(Path('resume'), kit, text)}. Attach it to the chat with "
          "projects/apply-instructions.md.")
    return 0


def _cmd_applications(args: argparse.Namespace) -> int:
    """What's tracked, by stage, with follow-ups that are due. Reads only."""
    config = load_config()
    if args.demo:
        store, now = _demo_memory(), DEMO_TODAY
    else:
        store, now = Store(DB_PATH), datetime.now(config.tz)
    found = applications_view(store, config, now)
    if not found.applications:
        print("No applications tracked yet. `compass save <job-id>` or `compass apply <job-id>`.")
        return 0
    print("\n".join(application_summary(found)))
    if found.follow_ups:
        print("\nFollow up:")
        for a in found.follow_ups:
            print(f"  - {follow_up_line(a, now.astimezone(config.tz).date())}")
    for status in STATUSES:
        rows = [a for a in found.applications
                if a.status == status and (args.status in (None, status))]
        if rows:
            print(f"\n{status.capitalize()} ({len(rows)})")
            for a in rows:
                print(f"  {a.company} — {a.title}\n    {_application_line(a)}\n    id: {a.job_id}")
    return 0


def _port(text: str) -> int:
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise argparse.ArgumentTypeError(f"a port is a number from 1 to 65535, not {text!r}")
    return int(text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="compass", description="Personal study planner.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help: str, func) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help)
        p.add_argument("--demo", action="store_true", help="use fake data and no accounts")
        p.set_defaults(func=func)
        return p

    brief = add("brief", "build today's plan and write the morning brief", _cmd_brief)
    brief.add_argument("--no-llm", action="store_true",
                       help="don't call Claude: plain template, and new listings aren't scored")
    add("plan", "print today's plan as a table", _cmd_plan)
    add("tasks", "list tasks with IDs, due dates and estimates", _cmd_tasks)
    verify = add("check", "check that a brief has every Canvas assignment due soon", _cmd_check)
    verify.add_argument("--date", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="which day's brief (default today)")
    check = sub.add_parser("canvas-check", help="count Canvas courses and upcoming assignments")
    check.set_defaults(func=_cmd_canvas_check)
    add("jobs-check", "fetch and save internship listings, and count them by source",
        _cmd_jobs_check)
    jobs = add("jobs", "list recent US internships from the saved listings", _cmd_jobs)
    jobs.add_argument("--since", type=_hours, default=48, metavar="48h",
                      help="how far back, in hours or days (default 48h)")
    jobs.add_argument("--scored", action="store_true",
                      help="have Claude score new listings against your profile, and show the best")
    jobs.add_argument("--all", action="store_true",
                      help="with --scored: also list low scores and dropped listings")
    stats = add("jobs-stats", "compare what each internship source adds", _cmd_jobs_stats)
    stats.add_argument("--days", type=_days, default=14,
                       help="count jobs posted in this many days (default 14)")
    auth = sub.add_parser("auth", help="sign in to an account once")
    auth.add_argument("service", choices=["google"])
    auth.add_argument("--no-browser", action="store_true",
                      help="print the sign-in link instead of opening a browser")
    auth.set_defaults(func=_cmd_auth)
    add("resume-check", "list the files and sections of your resume in resume/",
        _cmd_resume_check)
    tail = add("tailor", "make a copy of your resume aimed at one job", _cmd_tailor)
    tail.add_argument("job_id", nargs="?", help="the job's ID or link, as `compass jobs` shows it")
    tail.add_argument("--description", metavar="FILE",
                      help="a text file with the job description (default: read the job's page)")
    tail.add_argument("--pdf", action="store_true", help="also make a PDF of the copy (tectonic)")
    tail.add_argument("--dry-run", action="store_true", help="show the changes without writing")
    cover = add("cover", "draft a cover letter for one job", _cmd_cover)
    cover.add_argument("job_id", nargs="?", help="the job's ID or link, as `compass jobs` shows it")
    cover.add_argument("--description", metavar="FILE",
                       help="a text file with the job description (default: read the job's page)")
    cover.add_argument("--to", metavar='"NAME, TITLE"',
                       help="who the letter goes to, if the posting says (default: hiring team)")
    cover.add_argument("--to-email", metavar="EMAIL", help="their email, for the address block")
    cover.add_argument("--address", metavar="LINES",
                       help="the company's address, lines separated by ';' (default: the job's "
                            "location)")
    cover.add_argument("--best", action="store_true", help="use the stronger model (costs more)")
    cover.add_argument("--pdf", action="store_true", help="also make a PDF, in your resume's look")
    cover.add_argument("--dry-run", action="store_true", help="show the draft without writing")
    pdf = add("pdf", "make a PDF of a tailored resume or cover letter", _cmd_pdf)
    pdf.add_argument("file", help="a .tex or .md file in resume/tailored/")
    gcheck = sub.add_parser("gcal-check", help="count Google Calendar events per day")
    gcheck.set_defaults(func=_cmd_gcal_check)
    lcheck = sub.add_parser("llm-check", help="make one tiny Claude call and show token counts")
    lcheck.set_defaults(func=_cmd_llm_check)
    mcp = add("mcp", "run the MCP server for Claude Desktop", _cmd_mcp)
    mcp.add_argument("--dir", help="the Compass folder (needed when started from somewhere else)")
    dash = add("dashboard", "show today's plan, deadlines and internships in the browser",
               _cmd_dashboard)
    dash.add_argument("--port", type=_port, default=8765, help="local port (default 8765)")
    syncing = add("sync", "share compass.db with the scheduled run", _cmd_sync)
    syncing.add_argument("--pull-only", action="store_true",
                         help="only update this laptop: upload nothing")
    state = add("state", "for the scheduled run: fetch or upload the shared database", _cmd_state)
    state.add_argument("action", choices=["restore", "save"])
    state.add_argument("--log", help="with save: a log file to upload as logs/last-run.log")
    for name, help_text in (("save", "remember a job to apply to"),
                            ("apply", "record that you applied (you submit; Compass never does)"),
                            ("status", "record what happened with an application")):
        track = add(name, help_text, _cmd_track)
        track.set_defaults(command=name)
        track.add_argument("job_id", nargs="?", help="the job's ID or link")
        if name == "status":
            track.add_argument("status", choices=STATUSES)
        track.add_argument("--note", nargs="+", help="anything to remember")
        if name != "save":
            track.add_argument("--date", type=_date_arg, help="when it happened (default today)")
            track.add_argument("--follow-up", type=_date_arg,
                               help="when to follow up (default: 10 days after applying)")
        if name == "apply":
            track.add_argument("--resume", metavar="FILE",
                               help="the PDF sent, from resume/tailored/ (default: this company's)")
            track.add_argument("--cover", metavar="FILE", help="the cover letter sent, likewise")
    kit = add("kit", "write what a chat needs to fill one application", _cmd_kit)
    kit.add_argument("job_id", nargs="?", help="the job's ID or link")
    tracked = add("applications", "list tracked applications and follow-ups", _cmd_applications)
    tracked.add_argument("--status", choices=STATUSES)
    est = add("estimate", "set your own estimate for a task", _cmd_estimate)
    est.add_argument("task_id")
    est.add_argument("minutes", type=int)
    log = add("log", "record time you spent on a task", _cmd_log)
    log.add_argument("task_id")
    log.add_argument("minutes", type=int)
    log.add_argument("note", nargs="*", help="what you got done (optional)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except FileNotFoundError as exc:
        if Path(exc.filename or "").name != "config.yaml":
            raise
        print("config.yaml not found. Run compass from the Compass folder.", file=sys.stderr)
        return 1
    except ValidationError as exc:
        print(f"config.yaml is invalid:\n{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from .models import (
    STATUSES, ApplicationEvent, Block, Change, DayPlan, Event, Internships, Job, JobBoard,
    JobFind, Task,
)

# Version 0. Never edit: later changes go in MIGRATIONS.
SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, title TEXT, source TEXT, course TEXT, due TEXT,
  points REAL, est_minutes INTEGER, est_override INTEGER, done_minutes INTEGER,
  submitted INTEGER, url TEXT
);
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY, title TEXT, start TEXT, end TEXT, kind TEXT,
  created_by_agent INTEGER
);
CREATE TABLE IF NOT EXISTS plans (
  date TEXT, block_start TEXT, block_end TEXT, kind TEXT, task_id TEXT
);
CREATE TABLE IF NOT EXISTS changes (
  entity_id TEXT, field TEXT, old TEXT, new TEXT, detected_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  workflow TEXT, started TEXT, finished TEXT, status TEXT, errors TEXT
);
CREATE TABLE IF NOT EXISTS llm_calls (
  agent TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER,
  cost REAL, cache_hit INTEGER, ts TEXT
);
"""

# Migration N (1-based) brings the database to `PRAGMA user_version` N. Append only.
MIGRATIONS = [
    "ALTER TABLE tasks ADD COLUMN missing INTEGER DEFAULT 0;",  # 1 (step 1.3)
    # 2 (step 1.4, D5): manual estimates become append-only user rows. Existing values from
    # tasks.est_override (no longer read) are copied over with an epoch timestamp, so any
    # newer override wins.
    """
    CREATE TABLE estimate_overrides (
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL, minutes INTEGER NOT NULL,
      created_at TEXT NOT NULL
    );
    CREATE INDEX estimate_overrides_task ON estimate_overrides (task_id);
    INSERT INTO estimate_overrides (id, task_id, minutes, created_at)
      SELECT lower(hex(randomblob(16))), id, est_override, '1970-01-01T00:00:00+00:00'
      FROM tasks WHERE est_override IS NOT NULL;
    """,
    # 3 (step 1.6): all-day and free/busy flags on events.
    """
    ALTER TABLE events ADD COLUMN all_day INTEGER DEFAULT 0;
    ALTER TABLE events ADD COLUMN busy INTEGER DEFAULT 1;
    """,
    # 4 (step 1.7): block titles, and the tasks a plan couldn't fit, so a plan round-trips.
    """
    ALTER TABLE plans ADD COLUMN title TEXT DEFAULT '';
    CREATE TABLE plan_unplaced (date TEXT NOT NULL, position INTEGER NOT NULL, task_id TEXT NOT NULL);
    """,
    # 5 (step 2.3, D5): logged study time as append-only user rows. A task's done_minutes is
    # their sum; the tasks.done_minutes column (nothing ever logged to it) is no longer read.
    """
    CREATE TABLE progress (
      id TEXT PRIMARY KEY, task_id TEXT NOT NULL, minutes INTEGER NOT NULL,
      note TEXT NOT NULL DEFAULT '', logged_at TEXT NOT NULL,
      source TEXT NOT NULL CHECK (source IN ('mcp', 'cli'))
    );
    CREATE INDEX progress_task ON progress (task_id);
    """,
    # 6 (step 2.4): internship listings.
    """
    CREATE TABLE jobs (
      id TEXT PRIMARY KEY, source TEXT NOT NULL, company TEXT NOT NULL, title TEXT NOT NULL,
      location TEXT NOT NULL DEFAULT '', remote INTEGER NOT NULL DEFAULT 0,
      url TEXT NOT NULL DEFAULT '', season TEXT NOT NULL DEFAULT '', posted_at TEXT,
      first_seen TEXT NOT NULL, score INTEGER, reason TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX jobs_first_seen ON jobs (first_seen);
    """,
    # 7 (step 2.6): company job boards to check, and when each was last checked.
    """
    CREATE TABLE job_boards (
      provider TEXT NOT NULL, board TEXT NOT NULL, company TEXT NOT NULL DEFAULT '',
      added_at TEXT NOT NULL, last_checked TEXT, PRIMARY KEY (provider, board)
    );
    """,
    # 8 (step 2.7): eligibility marks from the job lists, comma separated.
    "ALTER TABLE jobs ADD COLUMN flags TEXT NOT NULL DEFAULT '';",
    # 9 (step 2.8): the scout's first-pass verdict, so a listing is only sent once.
    "ALTER TABLE jobs ADD COLUMN screen TEXT NOT NULL DEFAULT '';",
    # 10 (step 2.10): each day's internship list as it was shown, merged flags and all.
    "CREATE TABLE internship_lists (date TEXT PRIMARY KEY, data TEXT NOT NULL);",
    # 11 (step 4.3, D5): listings logged from a chat hunt, as append-only user rows.
    """
    CREATE TABLE job_finds (
      id TEXT PRIMARY KEY, company TEXT NOT NULL, title TEXT NOT NULL, location TEXT NOT NULL,
      url TEXT NOT NULL, posted_at TEXT NOT NULL, found_at TEXT NOT NULL
    );
    """,
    # 12 (step 4.8, D5): applications as append-only events. The current status is the latest.
    """
    CREATE TABLE application_events (
      id TEXT PRIMARY KEY, job_id TEXT NOT NULL, company TEXT NOT NULL, title TEXT NOT NULL,
      url TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, happened_on TEXT NOT NULL,
      note TEXT NOT NULL DEFAULT '', resume_file TEXT NOT NULL DEFAULT '',
      cover_file TEXT NOT NULL DEFAULT '', follow_up_on TEXT, created_at TEXT NOT NULL
    );
    CREATE INDEX application_events_job ON application_events (job_id);
    """,
]

PROGRESS_MINUTES = (1, 600)  # one entry: at least a minute, at most ten hours

# Tables of things the user typed (D5): append-only rows with a UUID `id`. Sync only ever adds to
# them. Every other table is derived and can be replaced. A new user table must be listed here.
USER_TABLES = ("progress", "estimate_overrides", "job_finds", "application_events")

# Task fields compared for change detection.
TRACKED = ("title", "due", "points", "submitted")


def _iso(d: datetime | None) -> str | None:
    """Datetimes are stored as UTC ISO strings (D2). Naive datetimes are a bug, so they're refused."""
    if d is None:
        return None
    if d.utcoffset() is None:
        raise ValueError(f"naive datetime given to the store: {d!r}")
    return d.astimezone(timezone.utc).isoformat()


def _dt(s: str | None) -> datetime | None:
    """Read back as an aware UTC datetime."""
    return datetime.fromisoformat(s).astimezone(timezone.utc) if s else None


class Store:
    def __init__(self, path: str = "compass.db"):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        # The MCP server keeps a connection open while `compass brief` writes: WAL lets them
        # overlap, and a blocked writer waits instead of failing. (:memory: ignores WAL.)
        self.db.execute("PRAGMA busy_timeout = 5000")
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        for number, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            self.db.executescript(f"BEGIN; {sql} PRAGMA user_version = {number}; COMMIT;")

    @property
    def version(self) -> int:
        return self.db.execute("PRAGMA user_version").fetchone()[0]

    @staticmethod
    def version_of(path: str) -> int | None:
        """A database file's schema version, without changing it. None if it isn't a Compass
        database."""
        if not Path(path).is_file():
            return None
        db = sqlite3.connect(path)
        try:
            found = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone()
            return db.execute("PRAGMA user_version").fetchone()[0] if found else None
        except sqlite3.DatabaseError:
            return None
        finally:
            db.close()

    def close(self) -> None:
        self.db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def backup_to(self, path: str) -> None:
        """A complete copy through SQLite. Copying the file can miss writes still in the WAL."""
        copy = sqlite3.connect(path)
        try:
            self.db.backup(copy)
        finally:
            copy.close()

    @contextmanager
    def _attached(self, path: str) -> Iterator[None]:
        """Attach another database as `other` for one transaction that locks out other writers."""
        self.db.execute("ATTACH DATABASE ? AS other", (path,))
        try:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise
        finally:
            self.db.execute("DETACH DATABASE other")

    def _columns(self, table: str) -> str:
        return ", ".join(r["name"] for r in self.db.execute(f"PRAGMA main.table_info({table})"))

    def _add_rows(self, table: str) -> int:
        columns = self._columns(table)
        return self.db.execute(
            f"INSERT INTO main.{table} ({columns}) SELECT {columns} FROM other.{table}"
            f" WHERE id NOT IN (SELECT id FROM main.{table}) ORDER BY rowid").rowcount

    def add_user_rows(self, path: str) -> int:
        """Add the user rows in the database at `path` that aren't here yet. Returns how many.
        Both must have the current schema."""
        with self._attached(path):
            return sum(self._add_rows(table) for table in USER_TABLES)

    def adopt(self, path: str) -> None:
        """Take the database at `path` as the truth for derived tables, in one transaction. User
        rows here are kept, and its missing ones added. Both must have the current schema."""
        with self._attached(path):
            tables = [r["name"] for r in self.db.execute(
                "SELECT name FROM main.sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%'")]
            for table in tables:
                if table in USER_TABLES:
                    self._add_rows(table)
                    continue
                columns = self._columns(table)
                self.db.execute(f"DELETE FROM main.{table}")
                self.db.execute(f"INSERT INTO main.{table} ({columns})"
                                f" SELECT {columns} FROM other.{table} ORDER BY rowid")

    def upsert_task(self, t: Task, now: datetime) -> list[Change]:
        """Insert or update a task; return the tracked-field changes.

        A task that was marked missing and comes back is cleared, with a `status` change.
        """
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (t.id,)).fetchone()
        new = {"title": t.title, "due": _iso(t.due), "points": t.points,
               "submitted": int(t.submitted)}
        changes: list[Change] = []
        if row is None:
            self.db.execute(
                "INSERT INTO tasks (id, title, source, course, due, points, est_minutes,"
                " est_override, done_minutes, submitted, url, missing)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,0)",
                (t.id, t.title, t.source, t.course, new["due"], t.points,
                 t.est_minutes, None, t.done_minutes, new["submitted"], t.url))
        else:
            for f in TRACKED:
                if row[f] != new[f]:
                    changes.append(Change(entity_id=t.id, field=f, old=_s(row[f]),
                                          new=_s(new[f]), detected_at=now))
            if row["missing"]:
                changes.append(Change(entity_id=t.id, field="status", old="missing",
                                      new="present", detected_at=now))
            # Keep manual override and logged progress; refresh source fields.
            self.db.execute(
                "UPDATE tasks SET title=?, course=?, due=?, points=?, submitted=?, url=?,"
                " missing=0 WHERE id=?",
                (t.title, t.course, new["due"], t.points, new["submitted"], t.url, t.id))
        self._record(changes)
        self.db.commit()
        return changes

    def mark_missing(self, task_id: str, now: datetime) -> Change | None:
        """Mark a stored task missing. Returns None if it's unknown or already missing."""
        cur = self.db.execute(
            "UPDATE tasks SET missing=1 WHERE id=? AND missing=0", (task_id,))
        if cur.rowcount == 0:
            return None
        change = Change(entity_id=task_id, field="status", old="present", new="missing",
                        detected_at=now)
        self._record([change])
        self.db.commit()
        return change

    def _record(self, changes: list[Change]) -> None:
        self.db.executemany("INSERT INTO changes VALUES (?,?,?,?,?)",
                            [(c.entity_id, c.field, c.old, c.new, _iso(c.detected_at))
                             for c in changes])

    def set_estimate(self, task_id: str, minutes: int, now: datetime) -> None:
        """Record a manual estimate (user data, D5): an append-only row, and the latest wins."""
        if minutes < 0:
            raise ValueError(f"estimate must not be negative: {minutes}")
        if self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone() is None:
            raise KeyError(f"unknown task: {task_id}")
        self.db.execute("INSERT INTO estimate_overrides VALUES (?,?,?,?)",
                        (uuid.uuid4().hex, task_id, minutes, _iso(now)))
        self.db.commit()

    def get_overrides(self) -> dict[str, int]:
        """Latest manual estimate per task. Ties on time break by id, so every copy agrees."""
        rows = self.db.execute(
            "SELECT task_id, minutes FROM estimate_overrides ORDER BY created_at, id")
        return {r["task_id"]: r["minutes"] for r in rows}

    def add_progress(self, task_id: str, minutes: int, note: str, source: str,
                     now: datetime) -> str:
        """Record time spent on a task (user data, D5). Append-only. Returns the new row's ID."""
        low, high = PROGRESS_MINUTES
        if not low <= minutes <= high:
            raise ValueError(f"minutes must be from {low} to {high}: {minutes}")
        if source not in ("mcp", "cli"):
            raise ValueError(f"unknown progress source: {source!r}")
        if self.db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone() is None:
            raise KeyError(f"unknown task: {task_id}")
        row_id = uuid.uuid4().hex
        self.db.execute(
            "INSERT INTO progress (id, task_id, minutes, note, logged_at, source)"
            " VALUES (?,?,?,?,?,?)", (row_id, task_id, minutes, note, _iso(now), source))
        self.db.commit()
        return row_id

    def get_done_minutes(self) -> dict[str, int]:
        """Total logged minutes per task."""
        rows = self.db.execute("SELECT task_id, SUM(minutes) AS total FROM progress GROUP BY task_id")
        return {r["task_id"]: r["total"] for r in rows}

    def set_auto_estimate(self, task_id: str, minutes: int) -> None:
        """Set the automatic estimate. Manual overrides are separate and untouched."""
        self.db.execute("UPDATE tasks SET est_minutes=? WHERE id=?", (minutes, task_id))
        self.db.commit()

    def get_tasks(self, source: str | None = None) -> list[Task]:
        if source is None:
            rows = self.db.execute("SELECT * FROM tasks")
        else:
            rows = self.db.execute("SELECT * FROM tasks WHERE source=?", (source,))
        overrides = self.get_overrides()
        done = self.get_done_minutes()
        out = []
        for r in rows:
            est = overrides.get(r["id"], r["est_minutes"])
            out.append(Task(
                id=r["id"], title=r["title"], source=r["source"], course=r["course"],
                due=_dt(r["due"]), points=r["points"], est_minutes=est,
                done_minutes=done.get(r["id"], 0), submitted=bool(r["submitted"]), url=r["url"],
                missing=bool(r["missing"])))
        return out

    def replace_events(self, events: list[Event], source: str | None = None) -> None:
        """Calendar is a snapshot: replace fetched events each run.

        With `source`, only that source's events (IDs starting `source:`) are replaced, so a
        failed fetch from one calendar never wipes another's events. Without it, all are.
        """
        if source is not None:
            wrong = [e.id for e in events if not e.id.startswith(f"{source}:")]
            if wrong:
                raise ValueError(f"events not from {source!r}: {wrong}")
        rows = [(e.id, e.title, _iso(e.start), _iso(e.end), e.kind, int(e.created_by_agent),
                 int(e.all_day), int(e.busy))
                for e in events]
        if source is None:
            self.db.execute("DELETE FROM events")
        else:
            prefix = f"{source}:"
            self.db.execute("DELETE FROM events WHERE substr(id, 1, ?) = ?", (len(prefix), prefix))
        self.db.executemany(
            "INSERT INTO events (id, title, start, end, kind, created_by_agent, all_day, busy)"
            " VALUES (?,?,?,?,?,?,?,?)", rows)
        self.db.commit()

    def get_events(self) -> list[Event]:
        return [Event(id=r["id"], title=r["title"], start=_dt(r["start"]), end=_dt(r["end"]),
                      kind=r["kind"], created_by_agent=bool(r["created_by_agent"]),
                      all_day=bool(r["all_day"]), busy=bool(r["busy"]))
                for r in self.db.execute("SELECT * FROM events")]

    def get_changes(self) -> list[Change]:
        return [Change(entity_id=r["entity_id"], field=r["field"], old=r["old"], new=r["new"],
                       detected_at=_dt(r["detected_at"]))
                for r in self.db.execute("SELECT * FROM changes ORDER BY rowid")]

    def save_plan(self, plan: DayPlan) -> None:
        """Replace the stored plan for `plan.date`."""
        day = plan.date.isoformat()
        with self.db:
            self.db.execute("DELETE FROM plans WHERE date=?", (day,))
            self.db.execute("DELETE FROM plan_unplaced WHERE date=?", (day,))
            self.db.executemany(
                "INSERT INTO plans (date, block_start, block_end, kind, task_id, title)"
                " VALUES (?,?,?,?,?,?)",
                [(day, _iso(b.start), _iso(b.end), b.kind, b.task_id, b.title)
                 for b in plan.blocks])
            self.db.executemany("INSERT INTO plan_unplaced VALUES (?,?,?)",
                                [(day, i, task_id) for i, task_id in enumerate(plan.unplaced)])

    def get_plan(self, day: date) -> DayPlan | None:
        key = day.isoformat()
        rows = self.db.execute(
            "SELECT * FROM plans WHERE date=? ORDER BY block_start, rowid", (key,)).fetchall()
        unplaced = [r["task_id"] for r in self.db.execute(
            "SELECT task_id FROM plan_unplaced WHERE date=? ORDER BY position", (key,))]
        if not rows and not unplaced:
            return None
        return DayPlan(date=day, unplaced=unplaced, blocks=[
            Block(start=_dt(r["block_start"]), end=_dt(r["block_end"]), kind=r["kind"],
                  title=r["title"] or "", task_id=r["task_id"])
            for r in rows])

    def upsert_job(self, job: Job, now: datetime) -> bool:
        """Insert or refresh a listing. True when it's new.

        A new listing gets `first_seen = now`. Seeing it again refreshes what the source says but
        keeps `first_seen`, the scout's verdict, score and reason, and the earliest `posted_at`
        known, so a re-listed or re-parsed date never makes an old listing look fresh.
        """
        with self.db:
            return self._upsert_job(job, now)

    def upsert_jobs(self, jobs: list[Job], now: datetime) -> int:
        """`upsert_job` for many listings in one transaction. Returns how many were new."""
        with self.db:
            return sum(self._upsert_job(job, now) for job in jobs)

    def _upsert_job(self, job: Job, now: datetime) -> bool:
        row = self.db.execute("SELECT posted_at FROM jobs WHERE id=?", (job.id,)).fetchone()
        posted = _iso(job.posted_at)
        if row is None:
            self.db.execute(
                "INSERT INTO jobs (id, source, company, title, location, remote, url, season,"
                " posted_at, first_seen, score, reason, flags, screen)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job.id, job.source, job.company, job.title, job.location, int(job.remote),
                 job.url, job.season, posted, _iso(now), job.score, job.reason,
                 ",".join(job.flags), job.screen))
        else:
            known = [p for p in (row["posted_at"], posted) if p]
            earliest = min(known, key=_dt) if known else None
            self.db.execute(
                "UPDATE jobs SET source=?, company=?, title=?, location=?, remote=?, url=?,"
                " season=?, posted_at=?, flags=? WHERE id=?",
                (job.source, job.company, job.title, job.location, int(job.remote), job.url,
                 job.season, earliest, ",".join(job.flags), job.id))
        return row is None

    def get_jobs(self, since: datetime) -> list[Job]:
        """Listings first seen at or after `since`, newest first."""
        rows = self.db.execute(
            "SELECT * FROM jobs WHERE first_seen >= ? ORDER BY first_seen DESC, id", (_iso(since),))
        return [Job(id=r["id"], source=r["source"], company=r["company"], title=r["title"],
                    location=r["location"], remote=bool(r["remote"]), url=r["url"],
                    season=r["season"], posted_at=_dt(r["posted_at"]),
                    first_seen=_dt(r["first_seen"]), score=r["score"], reason=r["reason"],
                    screen=r["screen"],
                    flags=r["flags"].split(",") if r["flags"] else [])
                for r in rows]

    def save_judgements(self, jobs: list[Job]) -> None:
        """Store the scout's verdict, score and reason on listings that are already saved."""
        with self.db:
            self.db.executemany(
                "UPDATE jobs SET screen=?, score=?, reason=? WHERE id=?",
                [(j.screen, j.score, j.reason, j.id) for j in jobs])

    def save_internships(self, day: date, found: Internships) -> None:
        """Replace the internship list for `day`."""
        _iso(found.selected_at)  # refuses a naive time, like every other write
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO internship_lists VALUES (?,?)",
                            (day.isoformat(), found.model_dump_json()))

    def get_internships(self, day: date) -> Internships | None:
        row = self.db.execute(
            "SELECT data FROM internship_lists WHERE date=?", (day.isoformat(),)).fetchone()
        return Internships.model_validate_json(row["data"]) if row else None

    def get_internship_lists(self, since: date) -> dict[date, Internships]:
        """The saved daily lists dated `since` or later, oldest first."""
        rows = self.db.execute(
            "SELECT date, data FROM internship_lists WHERE date >= ? ORDER BY date",
            (since.isoformat(),))
        return {date.fromisoformat(r["date"]): Internships.model_validate_json(r["data"])
                for r in rows}

    def add_job_find(self, find: JobFind, now: datetime) -> None:
        """Append a listing logged from a chat, under a new ID, found at `now`."""
        with self.db:
            self.db.execute(
                "INSERT INTO job_finds (id, company, title, location, url, posted_at, found_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (str(uuid.uuid4()), find.company, find.title, find.location, find.url,
                 _iso(find.posted_at), _iso(now)))

    def get_job_finds(self) -> list[JobFind]:
        """Every chat find, oldest first."""
        rows = self.db.execute("SELECT * FROM job_finds ORDER BY found_at, rowid")
        return [JobFind(id=r["id"], company=r["company"], title=r["title"],
                        location=r["location"], url=r["url"], posted_at=_dt(r["posted_at"]),
                        found_at=_dt(r["found_at"])) for r in rows]

    def add_application_event(self, event: ApplicationEvent, now: datetime) -> str:
        """Append one step of an application under a new ID, recorded at `now`. Returns the ID."""
        if event.status not in STATUSES:
            raise ValueError(f"unknown status: {event.status!r}")
        row_id = str(uuid.uuid4())
        with self.db:
            self.db.execute(
                "INSERT INTO application_events (id, job_id, company, title, url, status,"
                " happened_on, note, resume_file, cover_file, follow_up_on, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (row_id, event.job_id, event.company, event.title, event.url, event.status,
                 event.happened_on.isoformat(), event.note, event.resume_file, event.cover_file,
                 event.follow_up_on.isoformat() if event.follow_up_on else None, _iso(now)))
        return row_id

    def get_application_events(self) -> list[ApplicationEvent]:
        """Every event, in the order they happened (then the order they were recorded)."""
        rows = self.db.execute("SELECT * FROM application_events"
                               " ORDER BY happened_on, created_at, rowid")
        return [ApplicationEvent(
            id=r["id"], job_id=r["job_id"], company=r["company"], title=r["title"], url=r["url"],
            status=r["status"], happened_on=date.fromisoformat(r["happened_on"]), note=r["note"],
            resume_file=r["resume_file"], cover_file=r["cover_file"],
            follow_up_on=date.fromisoformat(r["follow_up_on"]) if r["follow_up_on"] else None,
            created_at=_dt(r["created_at"])) for r in rows]

    def add_job_boards(self, boards: list[JobBoard], now: datetime) -> int:
        """Add boards that aren't known yet. Known ones are left as they are. Returns how many."""
        with self.db:
            return sum(self.db.execute(
                "INSERT OR IGNORE INTO job_boards (provider, board, company, added_at)"
                " VALUES (?,?,?,?)", (b.provider, b.board, b.company, _iso(now))).rowcount
                for b in boards)

    def get_job_boards(self, limit: int | None = None) -> list[JobBoard]:
        """Boards in the order to check them: never checked first, then the longest ago."""
        rows = self.db.execute(
            "SELECT * FROM job_boards ORDER BY last_checked IS NOT NULL, last_checked, board,"
            " provider LIMIT ?", (-1 if limit is None else limit,))
        return [JobBoard(provider=r["provider"], board=r["board"], company=r["company"],
                         last_checked=_dt(r["last_checked"])) for r in rows]

    def mark_boards_checked(self, boards: list[JobBoard], now: datetime) -> None:
        with self.db:
            self.db.executemany(
                "UPDATE job_boards SET last_checked=? WHERE provider=? AND board=?",
                [(_iso(now), b.provider, b.board) for b in boards])

    def log_llm_call(self, agent: str, model: str, input_tokens: int, output_tokens: int,
                     cost: float, cache_hit: bool, ts: datetime) -> None:
        self.db.execute("INSERT INTO llm_calls VALUES (?,?,?,?,?,?,?)",
                        (agent, model, input_tokens, output_tokens, cost, int(cache_hit), _iso(ts)))
        self.db.commit()

    def llm_tokens_since(self, agent: str, since: datetime) -> int:
        """Input plus output tokens the agent used since `since` (UTC strings compare in order)."""
        row = self.db.execute(
            "SELECT COALESCE(SUM(input_tokens + output_tokens), 0) FROM llm_calls"
            " WHERE agent=? AND ts >= ?", (agent, _iso(since))).fetchone()
        return int(row[0])

    def llm_cost_since(self, since: datetime, agents: tuple[str, ...]) -> float:
        """What those agents have cost since `since`, in USD."""
        marks = ",".join("?" * len(agents))
        row = self.db.execute(
            f"SELECT COALESCE(SUM(cost), 0) FROM llm_calls WHERE agent IN ({marks}) AND ts >= ?",
            (*agents, _iso(since))).fetchone()
        return float(row[0])

    def last_run_status(self, workflow: str) -> str | None:
        row = self.db.execute(
            "SELECT status FROM runs WHERE workflow=? ORDER BY started DESC, rowid DESC LIMIT 1",
            (workflow,)).fetchone()
        return row["status"] if row else None

    def log_run(self, workflow: str, started: datetime, finished: datetime, status: str,
                errors: str = "") -> None:
        self.db.execute("INSERT INTO runs VALUES (?,?,?,?,?)",
                        (workflow, _iso(started), _iso(finished), status, errors))
        self.db.commit()


def _s(v):
    return None if v is None else str(v)

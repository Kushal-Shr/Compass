"""`compass sync`: one database for the laptop and the scheduled run (temporary, until phase 6).

The shared copy of `compass.db` lives on the `state` branch of a private git repo (`sync.repo` in
config.yaml), never in the public code repo. The scheduled run owns it. The laptop only adds the
user's own rows (D5: progress and estimate overrides, append-only with UUIDs):

1. Clone `state` into a temporary folder.
2. Copy the local user rows it doesn't have into that copy.
3. If any were added (and this isn't pull-only), commit the copy and push it. A rejected push
   starts again from step 1, once.
4. Make the local database match: other tables are replaced, user rows are only ever added.

Step 4 is one transaction on the local database, not a file swap, so the MCP server's open
connection stays valid and a log written during a sync isn't lost. If there's no `state` branch
yet, a full sync creates it from the local database.

Git only runs inside temporary folders, so the Compass checkout is never touched.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from .store import MIGRATIONS, Store

BRANCH = "state"
DB_NAME = "compass.db"
TIMEOUT = 60  # seconds for each git command
_AUTHOR = ["-c", "user.name=Compass", "-c", "user.email=compass@localhost",
           "-c", "commit.gpgsign=false", "-c", f"core.hooksPath={os.devnull}"]
_URL_LOGIN = re.compile(r"(?<=://)[^/\s]*@")
_SSH_URL = re.compile(r"^(?:ssh://)?git@([^:/]+)[:/](.+)$")
# What git says when a server wants a sign-in before showing a repo, or says it isn't there.
_NEEDS_LOGIN = re.compile(r"could not read Username|Authentication failed|terminal prompts "
                          r"disabled|[Rr]epository (?:'[^']*' )?not found|error: 40[134]")


class SyncError(Exception):
    pass


class _Rejected(SyncError):
    """The push didn't go through, usually because the other side pushed first."""


class SyncResult(BaseModel):
    outcome: Literal["created", "pushed", "pulled", "no_state"]
    pushed: int = 0   # local rows added to the shared database
    unsent: int = 0   # pull-only: local rows the shared database doesn't have


def _git(args: list[str], cwd: Path, timeout: float = TIMEOUT,
         env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run git. It can never prompt or touch stdin/stdout, which carry the MCP protocol."""
    base = {k: v for k, v in os.environ.items()
            if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    base.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    base.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
    base.update(env or {})
    try:
        return subprocess.run(["git", *args], cwd=cwd, env=base, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SyncError(f"git took longer than {timeout:.0f} s. Check your connection.") from None
    except FileNotFoundError:
        raise SyncError("git isn't installed or isn't on the PATH.") from None


def _checked(args: list[str], cwd: Path, timeout: float, doing: str,
             error: type[SyncError] = SyncError) -> str:
    done = _git(args, cwd, timeout)
    if done.returncode != 0:
        lines = [line for line in done.stderr.splitlines() if line.strip()]
        # A URL in git's message could carry a token.
        why = _URL_LOGIN.sub("", " / ".join(lines[-3:]))[:300] or "no message"
        raise error(f"Couldn't {doing}: {why}")
    return done.stdout


def _require_private(repo: str, scratch: Path, timeout: float) -> None:
    """Refuse to upload to a repo that anyone can read without signing in."""
    ssh = _SSH_URL.match(repo)
    url = f"https://{ssh[1]}/{ssh[2]}" if ssh else _URL_LOGIN.sub("", repo)
    if not url.startswith(("http://", "https://")):
        return  # a folder on this computer
    anonymous = {"HOME": str(scratch), "XDG_CONFIG_HOME": str(scratch),
                 "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_ASKPASS": "", "SSH_ASKPASS": ""}
    done = _git(["-c", "credential.helper=", "ls-remote", url], scratch, timeout, anonymous)
    if done.returncode == 0:
        raise SyncError("Not uploading: the sync repo can be read by anyone. It holds your "
                        "assignments and calendar, so make it private.")
    if not _NEEDS_LOGIN.search(done.stderr):
        raise SyncError("Not uploading: couldn't confirm that the sync repo is private. Check "
                        "your connection and try again.")


def _has_state(repo: str, scratch: Path, timeout: float) -> bool:
    return bool(_checked(["ls-remote", "--heads", repo, f"refs/heads/{BRANCH}"], scratch,
                         timeout, "reach the sync repo").strip())


def _commit_and_push(work: Path, repo: str, message: str, timeout: float) -> None:
    _require_private(repo, work.parent, timeout)
    _checked(["add", "--force", DB_NAME], work, timeout, "stage the database")
    _checked([*_AUTHOR, "commit", "--quiet", "-m", message], work, timeout, "commit the database")
    _checked(["push", "--quiet", "origin", f"HEAD:refs/heads/{BRANCH}"], work, timeout,
             "push the database", _Rejected)


def _create(repo: str, local: Path, scratch: Path, timeout: float) -> SyncResult:
    work = scratch / "work"
    work.mkdir()
    _checked(["init", "--quiet"], work, timeout, "prepare the state branch")
    _checked(["remote", "add", "origin", repo], work, timeout, "prepare the state branch")
    with Store(str(local)) as store:
        store.backup_to(str(work / DB_NAME))
    _commit_and_push(work, repo, "Start from the laptop's database", timeout)
    return SyncResult(outcome="created")


def _attempt(repo: str, local: Path, push: bool, scratch: Path, timeout: float) -> SyncResult:
    if not _has_state(repo, scratch, timeout):
        if push and local.exists():
            return _create(repo, local, scratch, timeout)
        return SyncResult(outcome="no_state")
    work = scratch / "work"
    _checked(["clone", "--quiet", "--depth", "1", "--single-branch", "--branch", BRANCH, repo,
              str(work)], scratch, timeout, "download the shared database")
    shared = work / DB_NAME
    version = Store.version_of(str(shared))
    if version is None:
        raise SyncError(f"The {BRANCH} branch has no usable {DB_NAME}. Nothing was changed.")
    if version > len(MIGRATIONS):
        raise SyncError("The shared database comes from a newer Compass. Update this copy "
                        "(git pull), then sync again. Nothing was changed.")
    with Store(str(local)) as mine:  # opening it also brings an old schema up to date
        with Store(str(shared)) as theirs:
            new = theirs.add_user_rows(str(local))
        if new and push:
            _commit_and_push(work, repo, f"Add {new} entries from the laptop", timeout)
        mine.adopt(str(shared))
    if new and push:
        return SyncResult(outcome="pushed", pushed=new)
    return SyncResult(outcome="pulled", unsent=new)


def sync(repo: str, local: str | Path = DB_NAME, push: bool = True,
         timeout: float = TIMEOUT) -> SyncResult:
    """Bring the local and shared databases together. With `push=False`, only pull."""
    local = Path(local).resolve()
    for last in (False, True):
        with tempfile.TemporaryDirectory(prefix="compass-sync-") as scratch:
            try:
                return _attempt(repo, local, push, Path(scratch), timeout)
            except _Rejected:
                if last:
                    raise
    raise AssertionError("unreachable")

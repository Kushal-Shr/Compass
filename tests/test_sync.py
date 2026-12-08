"""`compass sync` against bare git repos in temporary folders. No network."""

import asyncio
import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml
from mcp import Client
from pydantic import ValidationError

from compass import cli, sync as syncing
from compass.config import Config, Secrets, load_config
from compass.demo import DEMO_TODAY
from compass.mcp import server as mcp_server
from compass.mcp.server import build_server
from compass.models import Block, DayPlan, Task
from compass.store import MIGRATIONS, USER_TABLES, Store
from compass.sync import SyncError, restore, save, sync

REPO = Path(__file__).resolve().parent.parent
CONFIG = load_config(REPO / "config.yaml")
NOW = DEMO_TODAY
real_git = syncing._git  # before the autouse network guard wraps it


@pytest.fixture(autouse=True)
def own_git_settings(monkeypatch):
    """This computer's git settings (signing, hooks, default branch) don't affect the tests."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def git(*args, cwd) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def remote(tmp_path) -> str:
    path = tmp_path / "state.git"
    git("init", "--quiet", "--bare", str(path), cwd=tmp_path)
    return str(path)


def essay(title="Essay", task_id="demo:1") -> Task:
    return Task(id=task_id, title=title, source="demo", due=NOW + timedelta(days=3))


def plan(title: str) -> DayPlan:
    return DayPlan(date=NOW.date(), blocks=[
        Block(start=NOW, end=NOW + timedelta(hours=1), kind="study", title=title)])


@pytest.fixture
def laptop(tmp_path) -> str:
    path = str(tmp_path / "laptop.db")
    with Store(path) as store:
        store.upsert_task(essay(), NOW)
        store.save_plan(plan("Old plan"))
    return path


def commits(remote: str) -> int:
    return int(git("rev-list", "--count", "state", cwd=remote))


def shared(remote: str, tmp_path: Path) -> Path:
    """A fresh checkout of the shared state."""
    folder = tmp_path / f"look{len(list(tmp_path.glob('look*')))}"
    git("clone", "--quiet", "--branch", "state", remote, str(folder), cwd=tmp_path)
    return folder


def cloud_run(remote: str, tmp_path: Path, change) -> None:
    """The scheduled run: take the shared database, change it, push it back."""
    folder = shared(remote, tmp_path)
    with Store(str(folder / "compass.db")) as store:
        change(store)
    git("add", "compass.db", cwd=folder)
    git("-c", "user.name=cloud", "-c", "user.email=cloud@localhost", "commit", "--quiet", "-m",
        "run", cwd=folder)
    git("push", "--quiet", "origin", "state", cwd=folder)


def progress(path) -> list[tuple]:
    with Store(str(path)) as store:
        return sorted(tuple(r) for r in store.db.execute(
            "SELECT task_id, minutes, note FROM progress"))


def titles(path) -> list[str]:
    with Store(str(path)) as store:
        return sorted(t.title for t in store.get_tasks())


def test_the_first_sync_creates_the_state_branch(remote, laptop, tmp_path):
    with Store(laptop) as store:
        store.add_progress("demo:1", 20, "intro", "cli", NOW)
    assert sync(remote, laptop).outcome == "created"
    folder = shared(remote, tmp_path)
    assert [p.name for p in folder.iterdir() if p.name != ".git"] == ["compass.db"]
    assert titles(folder / "compass.db") == ["Essay"]
    assert progress(folder / "compass.db") == [("demo:1", 20, "intro")]
    assert commits(remote) == 1


def test_local_rows_are_shared_once(remote, laptop, tmp_path):
    sync(remote, laptop)
    with Store(laptop) as store:
        store.add_progress("demo:1", 30, "draft", "mcp", NOW)
        store.set_estimate("demo:1", 200, NOW)
    first = sync(remote, laptop)
    assert (first.outcome, first.pushed) == ("pushed", 2)
    second = sync(remote, laptop)
    assert (second.outcome, second.pushed) == ("pulled", 0)
    assert commits(remote) == 2
    folder = shared(remote, tmp_path)
    assert progress(folder / "compass.db") == [("demo:1", 30, "draft")]
    with Store(str(folder / "compass.db")) as store:
        assert store.get_overrides() == {"demo:1": 200}
    assert progress(laptop) == [("demo:1", 30, "draft")]


def test_shared_tasks_and_plans_replace_local_ones(remote, laptop, tmp_path):
    sync(remote, laptop)

    def morning(store):
        store.upsert_task(essay("Essay (moved)"), NOW)
        store.upsert_task(essay("New lab", "demo:2"), NOW)
        store.save_plan(plan("Cloud plan"))
        store.add_progress("demo:2", 15, "cloud", "cli", NOW)

    cloud_run(remote, tmp_path, morning)
    with Store(laptop) as store:
        store.upsert_task(essay("Only here", "demo:9"), NOW)
        store.add_progress("demo:1", 40, "laptop", "cli", NOW)
    sync(remote, laptop)
    assert titles(laptop) == ["Essay (moved)", "New lab"]
    with Store(laptop) as store:
        assert [b.title for b in store.get_plan(NOW.date()).blocks] == ["Cloud plan"]
        assert store.get_changes()[0].field == "title"
    both = [("demo:1", 40, "laptop"), ("demo:2", 15, "cloud")]
    assert progress(laptop) == both
    assert progress(shared(remote, tmp_path) / "compass.db") == both


def test_an_open_connection_sees_the_new_data(remote, laptop, tmp_path):
    """The MCP server keeps one open while sync runs, and its later logs must be kept."""
    sync(remote, laptop)
    cloud_run(remote, tmp_path, lambda s: s.upsert_task(essay("Renamed"), NOW))
    open_store = Store(laptop)
    assert open_store.get_tasks()[0].title == "Essay"
    sync(remote, laptop, push=False)
    assert open_store.get_tasks()[0].title == "Renamed"
    open_store.add_progress("demo:1", 5, "after", "mcp", NOW)
    assert progress(laptop) == [("demo:1", 5, "after")]


def test_a_log_written_during_a_sync_is_not_lost(remote, laptop, monkeypatch):
    sync(remote, laptop)
    with Store(laptop) as store:
        store.add_progress("demo:1", 10, "before", "mcp", NOW)
    push = syncing._commit_and_push

    def push_while_logging(*args):
        push(*args)
        with Store(laptop) as store:
            store.add_progress("demo:1", 11, "during", "mcp", NOW)

    monkeypatch.setattr(syncing, "_commit_and_push", push_while_logging)
    assert sync(remote, laptop).pushed == 1
    assert progress(laptop) == [("demo:1", 10, "before"), ("demo:1", 11, "during")]
    monkeypatch.setattr(syncing, "_commit_and_push", push)
    assert sync(remote, laptop).pushed == 1  # it goes up next time


def test_pull_only_uploads_nothing(remote, laptop, tmp_path):
    sync(remote, laptop)
    cloud_run(remote, tmp_path, lambda s: s.upsert_task(essay("Renamed"), NOW))
    with Store(laptop) as store:
        store.add_progress("demo:1", 25, "", "cli", NOW)
    result = sync(remote, laptop, push=False)
    assert (result.outcome, result.pushed, result.unsent) == ("pulled", 0, 1)
    assert commits(remote) == 2
    assert titles(laptop) == ["Renamed"] and progress(laptop) == [("demo:1", 25, "")]


def test_with_no_state_branch_a_pull_changes_nothing(remote, laptop, tmp_path):
    before = Path(laptop).read_bytes()
    assert sync(remote, laptop, push=False).outcome == "no_state"
    assert Path(laptop).read_bytes() == before
    missing = tmp_path / "none.db"
    assert sync(remote, missing).outcome == "no_state"  # nothing to start a branch from
    assert not missing.exists()
    assert git("branch", "--list", cwd=remote) == ""


def test_a_new_laptop_gets_the_shared_database(remote, laptop, tmp_path):
    sync(remote, laptop)
    fresh = tmp_path / "fresh.db"
    assert sync(remote, fresh).outcome == "pulled"
    assert titles(fresh) == ["Essay"]


def test_the_users_checkout_is_untouched(remote, laptop, tmp_path, monkeypatch):
    checkout = tmp_path / "code"
    checkout.mkdir()
    git("init", "--quiet", "-b", "work", cwd=checkout)
    (checkout / "a.txt").write_text("committed")
    git("add", "a.txt", cwd=checkout)
    git("-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "--quiet", "-m", "a",
        cwd=checkout)
    (checkout / "a.txt").write_text("being edited")

    def snapshot():
        return (git("status", "--porcelain", "--branch", cwd=checkout),
                git("for-each-ref", cwd=checkout), (checkout / "a.txt").read_text(),
                sorted(p.name for p in checkout.iterdir()),
                git("worktree", "list", cwd=checkout))

    before = snapshot()
    ran_in = []

    def spy(args, cwd, *rest):
        ran_in.append(Path(cwd))
        return real_git(args, cwd, *rest)

    monkeypatch.setattr(syncing, "_git", spy)
    monkeypatch.setenv("GIT_DIR", str(checkout / ".git"))  # as inside a git hook
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(syncing, "_git", spy)
    sync(remote, laptop)
    with Store(laptop) as store:
        store.add_progress("demo:1", 30, "", "cli", NOW)
    sync(remote, laptop)
    monkeypatch.delenv("GIT_DIR")
    assert snapshot() == before
    assert ran_in and not any(p == checkout or checkout in p.parents for p in ran_in)


def beaten_to_it(monkeypatch, remote, tmp_path, times: int) -> None:
    """The scheduled run pushes just before each of the first `times` laptop pushes."""
    push = syncing._commit_and_push
    left = [times]

    def late(*args):
        if left[0]:
            left[0] -= 1
            cloud_run(remote, tmp_path, lambda s: s.add_progress(
                "demo:1", 1 + left[0], "cloud", "cli", NOW))
        push(*args)

    monkeypatch.setattr(syncing, "_commit_and_push", late)


def test_a_rejected_push_starts_again_once(remote, laptop, tmp_path, monkeypatch):
    sync(remote, laptop)
    with Store(laptop) as store:
        store.add_progress("demo:1", 30, "laptop", "cli", NOW)
    beaten_to_it(monkeypatch, remote, tmp_path, times=1)
    assert sync(remote, laptop).pushed == 1
    both = [("demo:1", 1, "cloud"), ("demo:1", 30, "laptop")]
    assert progress(shared(remote, tmp_path) / "compass.db") == both
    assert progress(laptop) == both


def test_two_rejected_pushes_fail_and_keep_the_local_database(remote, laptop, tmp_path,
                                                              monkeypatch):
    sync(remote, laptop)
    with Store(laptop) as store:
        store.add_progress("demo:1", 30, "laptop", "cli", NOW)
    beaten_to_it(monkeypatch, remote, tmp_path, times=2)
    with pytest.raises(SyncError, match="push the database"):
        sync(remote, laptop)
    assert progress(laptop) == [("demo:1", 30, "laptop")]


@pytest.mark.parametrize("name, content", [("notes.txt", b"no database"),
                                           ("compass.db", b""),
                                           ("compass.db", b"not a database" * 100)])
def test_a_broken_state_branch_changes_nothing(remote, laptop, tmp_path, name, content):
    folder = tmp_path / "bad"
    folder.mkdir()
    git("init", "--quiet", "-b", "state", cwd=folder)
    (folder / name).write_bytes(content)
    git("add", "-f", name, cwd=folder)
    git("-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "--quiet", "-m", "x",
        cwd=folder)
    git("push", "--quiet", remote, "state", cwd=folder)
    with pytest.raises(SyncError, match="no usable compass.db"):
        sync(remote, laptop)
    assert titles(laptop) == ["Essay"] and commits(remote) == 1


def test_a_newer_shared_database_is_refused(remote, laptop, tmp_path):
    sync(remote, laptop)
    cloud_run(remote, tmp_path,
              lambda s: s.db.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}"))
    with pytest.raises(SyncError, match="newer Compass"):
        sync(remote, laptop)
    assert titles(laptop) == ["Essay"]


def test_an_unreachable_repo_is_explained(laptop, tmp_path):
    with pytest.raises(SyncError, match="reach the sync repo"):
        sync(str(tmp_path / "nowhere.git"), laptop)


def test_every_user_table_has_an_id():
    store = Store(":memory:")
    for table in USER_TABLES:
        assert "id" in store._columns(table).split(", ")


# --- never upload to a public repo -----------------------------------------------------------

def answering(monkeypatch, code: int, stderr: str = "") -> list:
    asked = []

    def fake(args, cwd, timeout=60, env=None):
        asked.append((args, env))
        return subprocess.CompletedProcess(args, code, "", stderr)

    monkeypatch.setattr(syncing, "_git", fake)
    return asked


@pytest.mark.parametrize("url", ["https://example.com/me/state.git",
                                 "git@example.com:me/state.git",
                                 "ssh://git@example.com/me/state.git"])
def test_a_repo_anyone_can_read_is_refused(monkeypatch, tmp_path, url):
    asked = answering(monkeypatch, 0)
    with pytest.raises(SyncError, match="make it private"):
        syncing._require_private(url, tmp_path, 5)
    (args, env), = asked
    assert args[-1] == "https://example.com/me/state.git"
    assert "credential.helper=" in args and env["HOME"] == str(tmp_path)  # asked without a login


@pytest.mark.parametrize("stderr", [
    "fatal: could not read Username for 'https://example.com': terminal prompts disabled",
    "fatal: Authentication failed for 'https://example.com/me/state.git/'",
    "remote: Repository not found.",
])
def test_a_repo_that_wants_a_sign_in_is_private(monkeypatch, tmp_path, stderr):
    answering(monkeypatch, 128, stderr)
    syncing._require_private("https://example.com/me/state.git", tmp_path, 5)


def test_an_unclear_answer_is_refused(monkeypatch, tmp_path):
    answering(monkeypatch, 128, "fatal: unable to access: Could not resolve host")
    with pytest.raises(SyncError, match="couldn't confirm"):
        syncing._require_private("https://example.com/me/state.git", tmp_path, 5)


def test_nothing_is_pushed_when_the_repo_is_public(remote, laptop, monkeypatch):
    def public(*args):
        raise SyncError("Not uploading")

    monkeypatch.setattr(syncing, "_require_private", public)
    with pytest.raises(SyncError, match="Not uploading"):
        sync(remote, laptop)
    assert git("branch", "--list", cwd=remote) == ""


def test_git_errors_never_show_a_token(monkeypatch, tmp_path):
    answering(monkeypatch, 128,
              "fatal: unable to access 'https://x:fakefakefakefake@example.com/me/s.git/'")
    with pytest.raises(SyncError) as err:
        syncing._checked(["ls-remote"], tmp_path, 5, "reach the sync repo")
    assert "fakefakefakefake" not in str(err.value) and "example.com" in str(err.value)


def test_the_config_refuses_a_token_in_the_url_without_repeating_it():
    data = CONFIG.model_dump() | {"sync": {"repo": "https://fakefakefakefake@example.com/s.git"}}
    for key in ("day_window", "protected"):
        data.pop(key)
    data |= {"day_window": {"start": "08:00", "end": "23:00"}, "protected": []}
    with pytest.raises(ValidationError, match="must not contain") as err:
        Config.model_validate(data)
    assert "fakefakefakefake" not in str(err.value)


# --- command line and MCP startup ------------------------------------------------------------

def test_compass_sync_demo(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    assert cli.main(["sync", "--demo"]) == 0
    out = capsys.readouterr().out
    assert "Created the shared database" in out
    assert "Shared 1 new entries" in out
    assert cli.main(["sync", "--demo", "--pull-only"]) == 0
    assert "1 entries are only on this laptop" in capsys.readouterr().out


def write_config(folder: Path, repo: str) -> None:
    text = (REPO / "config.yaml").read_text().split("\n# Where `compass sync`")[0]
    (folder / "config.yaml").write_text(f"{text}\nsync:\n  repo: '{repo}'\n")


def test_compass_sync_uses_the_configured_repo(tmp_path, remote, laptop, monkeypatch, capsys):
    write_config(tmp_path, remote)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DB_PATH", laptop)
    monkeypatch.setattr(cli, "load_env", lambda *a, **k: pytest.fail("sync read .env"))
    assert cli.main(["sync", "--pull-only"]) == 0
    assert "no shared database yet" in capsys.readouterr().out
    assert cli.main(["sync"]) == 0
    assert "Created" in capsys.readouterr().out


@pytest.mark.parametrize("repo, message", [
    ("", "Set sync.repo"),
    ("https://example.com/me/state.git", "Sync failed: network disabled in tests"),
])
def test_compass_sync_problems_are_explained(tmp_path, monkeypatch, capsys, repo, message):
    write_config(tmp_path, repo)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["sync"]) == 1
    assert message in capsys.readouterr().err


def with_sync_repo(repo: str) -> Config:
    return CONFIG.model_copy(update={"sync": CONFIG.sync.model_copy(update={"repo": repo})})


def test_mcp_startup_pulls_only_without_a_plan_for_today(monkeypatch):
    calls = []
    monkeypatch.setattr(cli, "sync", lambda *a, **k: calls.append((a, k)))
    store = Store(":memory:")
    store.save_plan(plan("x").model_copy(update={"date": NOW.date() - timedelta(days=1)}))
    cli._pull_if_stale(store, with_sync_repo(""), NOW)
    assert calls == []
    cli._pull_if_stale(store, with_sync_repo("somewhere"), NOW)
    assert calls == [(("somewhere", cli.DB_PATH),
                      {"push": False, "timeout": cli.STARTUP_SYNC_TIMEOUT})]
    store.save_plan(plan("today"))
    cli._pull_if_stale(store, with_sync_repo("somewhere"), NOW)
    assert len(calls) == 1


def test_a_failed_startup_pull_only_logs(capsys):
    cli._pull_if_stale(Store(":memory:"), with_sync_repo("https://example.com/me/s.git"), NOW)
    out, err = capsys.readouterr()
    assert out == ""  # stdout belongs to the protocol
    assert "Sync skipped: network disabled in tests" in err


# --- the scheduled run -----------------------------------------------------------------------

def files_for(tmp_path: Path, **texts) -> dict[str, Path]:
    out = {}
    for name, text in texts.items():
        path = tmp_path / f"{name}.txt"
        path.write_text(text)
        out[{"brief": "briefs/2026-11-30.md", "log": "logs/last-run.log"}[name]] = path
    return out


def runner_db(remote: str, tmp_path: Path) -> Path:
    path = tmp_path / "runner.db"
    assert restore(remote, path)
    return path


def test_restore_with_no_state_starts_fresh(remote, tmp_path):
    path = tmp_path / "runner.db"
    assert restore(remote, path) is False
    assert not path.exists()


def test_a_run_restores_works_and_saves(remote, laptop, tmp_path):
    sync(remote, laptop)
    db = runner_db(remote, tmp_path)
    assert titles(db) == ["Essay"]
    with Store(str(db)) as store:
        store.upsert_task(essay("New lab", "demo:2"), NOW)
        store.save_plan(plan("Cloud plan"))
    assert save(remote, db, files_for(tmp_path, brief="# brief", log="ran"), with_db=True)
    folder = shared(remote, tmp_path)
    assert (folder / "briefs" / "2026-11-30.md").read_text() == "# brief"
    assert (folder / "logs" / "last-run.log").read_text() == "ran"
    assert titles(folder / "compass.db") == ["Essay", "New lab"]
    sync(remote, laptop)
    assert titles(laptop) == ["Essay", "New lab"]
    with Store(laptop) as store:
        assert [b.title for b in store.get_plan(NOW.date()).blocks] == ["Cloud plan"]


def test_a_laptop_sync_keeps_the_briefs(remote, laptop, tmp_path):
    sync(remote, laptop)
    save(remote, runner_db(remote, tmp_path), files_for(tmp_path, brief="# kept"), with_db=True)
    with Store(laptop) as store:
        store.add_progress("demo:1", 30, "", "cli", NOW)
    assert sync(remote, laptop).outcome == "pushed"
    assert (shared(remote, tmp_path) / "briefs" / "2026-11-30.md").read_text() == "# kept"


@pytest.mark.parametrize("when", ["during the run", "just before the push"])
def test_time_logged_on_the_laptop_meanwhile_is_kept(remote, laptop, tmp_path, monkeypatch, when):
    sync(remote, laptop)
    db = runner_db(remote, tmp_path)
    with Store(str(db)) as store:
        store.save_plan(plan("Cloud plan"))
    if when == "during the run":
        cloud_run(remote, tmp_path, lambda s: s.add_progress("demo:1", 1, "cloud", "cli", NOW))
    else:
        beaten_to_it(monkeypatch, remote, tmp_path, times=1)
    save(remote, db, {}, with_db=True)
    found = shared(remote, tmp_path) / "compass.db"
    assert progress(found) == [("demo:1", 1, "cloud")]
    with Store(str(found)) as store:
        assert store.get_plan(NOW.date()).blocks[0].title == "Cloud plan"


def test_a_failed_run_uploads_only_its_log(remote, laptop, tmp_path):
    sync(remote, laptop)
    db = runner_db(remote, tmp_path)
    with Store(str(db)) as store:
        store.upsert_task(essay("Half done", "demo:2"), NOW)
    assert save(remote, db, files_for(tmp_path, log="traceback"), with_db=False)
    folder = shared(remote, tmp_path)
    assert (folder / "logs" / "last-run.log").read_text() == "traceback"
    assert titles(folder / "compass.db") == ["Essay"]


def test_a_failed_first_run_creates_nothing(remote, tmp_path):
    """A branch without a database would block every later sync."""
    assert save(remote, tmp_path / "x.db", files_for(tmp_path, log="x"), with_db=False) is False
    assert git("branch", "--list", cwd=remote) == ""


def test_a_first_run_can_create_the_branch(remote, laptop, tmp_path):
    assert save(remote, laptop, files_for(tmp_path, brief="# first"), with_db=True)
    assert titles(shared(remote, tmp_path) / "compass.db") == ["Essay"]


def test_saving_the_same_files_again_adds_no_commit(remote, laptop, tmp_path):
    sync(remote, laptop)
    files = files_for(tmp_path, log="same")
    save(remote, laptop, files, with_db=False)
    count = commits(remote)
    save(remote, laptop, files, with_db=False)
    assert commits(remote) == count


# --- automatic upload after logging ----------------------------------------------------------

def logging_server(laptop: str, config: Config, share=None):
    return build_server(Store(laptop), config, lambda: NOW, share)


def log(server, minutes=30, task_id="demo:1"):
    async def run():
        async with Client(server, raise_exceptions=True) as client:
            return await client.call_tool("log_progress",
                                          {"task_id": task_id, "minutes": minutes})

    return asyncio.run(run())


def test_compass_log_uploads_the_entry(tmp_path, remote, laptop, monkeypatch, capsys):
    sync(remote, laptop)
    write_config(tmp_path, remote)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DB_PATH", laptop)
    monkeypatch.setattr(cli, "load_env", lambda *a, **k: Secrets())
    assert cli.main(["log", "demo:1", "35", "outline"]) == 0
    assert "Uploaded to the shared database." in capsys.readouterr().out
    assert progress(shared(remote, tmp_path) / "compass.db") == [("demo:1", 35, "outline")]


def test_compass_log_keeps_the_entry_when_the_upload_fails(tmp_path, laptop, monkeypatch, capsys):
    write_config(tmp_path, str(tmp_path / "nowhere.git"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "DB_PATH", laptop)
    monkeypatch.setattr(cli, "load_env", lambda *a, **k: Secrets())
    assert cli.main(["log", "demo:1", "35"]) == 0
    out, err = capsys.readouterr()
    assert "Logged 35 min" in out and "Uploaded" not in out
    assert "Saved on this laptop, but not uploaded: Couldn't reach the sync repo" in err
    assert progress(laptop) == [("demo:1", 35, "")]


@pytest.mark.parametrize("args", [["log", "demo:110", "20", "--demo"], ["log", "demo:nope", "20"]])
def test_demo_and_rejected_logs_upload_nothing(monkeypatch, tmp_path, args):
    monkeypatch.chdir(REPO)
    monkeypatch.setattr(cli, "DB_PATH", str(tmp_path / "x.db"))
    monkeypatch.setattr(cli, "load_env", lambda *a, **k: Secrets())
    monkeypatch.setattr(cli, "_share", lambda config: pytest.fail("uploaded"))
    cli.main(args)


def test_a_chat_log_is_uploaded(remote, laptop, tmp_path, capsys):
    sync(remote, laptop)
    server = logging_server(laptop, CONFIG, share=lambda: cli._share(with_sync_repo(remote)))
    cli_db, cli.DB_PATH = cli.DB_PATH, laptop
    try:
        result = json.loads(log(server).content[0].text)
    finally:
        cli.DB_PATH = cli_db
    assert result["uploaded"] is True and "note" not in result
    assert result["logged_minutes"] == 30
    assert progress(shared(remote, tmp_path) / "compass.db") == [("demo:1", 30, "")]
    assert capsys.readouterr().out == ""  # stdout belongs to the protocol


def test_a_chat_log_says_when_it_wasnt_uploaded(laptop):
    result = json.loads(log(logging_server(laptop, CONFIG, share=lambda: False)).content[0].text)
    assert result["uploaded"] is False and "not uploaded yet" in result["note"]
    assert progress(laptop) == [("demo:1", 30, "")]


def test_the_answer_survives_a_sync_that_drops_the_task(remote, laptop, tmp_path, monkeypatch):
    """The shared database may not know a task only this laptop has fetched."""
    sync(remote, laptop)
    with Store(laptop) as store:
        store.upsert_task(essay("Only here", "demo:9"), NOW)
    monkeypatch.setattr(cli, "DB_PATH", laptop)
    server = logging_server(laptop, CONFIG, share=lambda: cli._share(with_sync_repo(remote)))
    result = log(server, task_id="demo:9")
    assert not result.is_error
    assert json.loads(result.content[0].text)["title"] == "Only here"
    assert progress(shared(remote, tmp_path) / "compass.db") == [("demo:9", 30, "")]


def test_a_rejected_chat_log_uploads_nothing(laptop):
    server = logging_server(laptop, CONFIG, share=lambda: pytest.fail("uploaded"))
    assert log(server, minutes=0).is_error


@pytest.mark.parametrize("repo, demo, shares", [("somewhere", False, True), ("", False, False),
                                                ("somewhere", True, False)])
def test_the_mcp_command_uploads_only_real_logs_with_a_repo(tmp_path, monkeypatch, repo, demo,
                                                            shares):
    write_config(tmp_path, repo)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "_pull_if_stale", lambda *a: None)
    given = []

    def build(store, config, clock, share=None, profile=None, resume_folder=None):
        given.append(share)
        return type("Server", (), {"run": lambda self: None})()

    monkeypatch.setattr(mcp_server, "build_server", build)
    assert cli.main(["mcp", *(["--demo"] if demo else [])]) == 0
    assert (given[0] is not None) == shares


def today_brief(folder: Path) -> Path:
    path = folder / "briefs" / f"{datetime.now(CONFIG.tz).date()}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text("# SECRET BRIEF Essay")
    return path


def test_compass_state_prints_nothing_personal(tmp_path, remote, laptop, monkeypatch, capsys):
    write_config(tmp_path, remote)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["state", "restore"]) == 0
    assert "starting fresh" in capsys.readouterr().out
    with Store("compass.db") as store:
        store.upsert_task(essay("SECRET TITLE"), NOW)
        store.log_run("morning", NOW, NOW, "partial", "SECRET ERROR")
    today_brief(tmp_path)
    (tmp_path / "run.log").write_text("SECRET LOG")
    assert cli.main(["state", "save", "--log", "run.log"]) == 0
    out, err = capsys.readouterr()
    assert out == "Saved the database and today's brief. Run status: partial.\n" and err == ""
    assert cli.main(["state", "restore"]) == 0
    assert "Restored" in capsys.readouterr().out


def test_compass_state_save_fails_without_a_brief(tmp_path, remote, laptop, monkeypatch, capsys):
    sync(remote, laptop)
    write_config(tmp_path, remote)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "run.log").write_text("SECRET LOG")
    assert cli.main(["state", "save", "--log", "run.log"]) == 1
    out, err = capsys.readouterr()
    assert "No brief was written" in err and "logs/last-run.log" in err
    assert "SECRET" not in out + err
    assert (shared(remote, tmp_path) / "logs" / "last-run.log").read_text() == "SECRET LOG"


def test_compass_state_demo(monkeypatch, capsys):
    monkeypatch.chdir(REPO)
    assert cli.main(["state", "restore", "--demo"]) == 0
    assert "Restored the database" in capsys.readouterr().out


# --- the workflow file -----------------------------------------------------------------------

def test_the_morning_workflow_keeps_personal_data_out_of_the_public_repo():
    text = (REPO / ".github" / "workflows" / "morning.yml").read_text()
    workflow = yaml.safe_load(text)
    assert set(workflow[True]) == {"schedule", "workflow_dispatch"}  # YAML reads `on` as True
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["brief"]["steps"]
    assert not any("upload" in step.get("uses", "") for step in steps)
    # Anything that prints titles writes to the private log, never to the public one.
    runs = [step["run"] for step in steps
            if any(c in step.get("run", "") for c in ("compass brief", "compass check"))]
    assert runs == ['compass brief > "$RUNNER_TEMP/run.log" 2>&1',
                    'compass check >> "$RUNNER_TEMP/run.log" 2>&1']
    names = [step.get("name", step.get("run")) for step in steps]
    assert names.index("Write the brief") < names.index("Check nothing was missed") \
        < names.index("Save to the state repo")  # a failed check still saves

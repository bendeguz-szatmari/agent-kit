"""The sweep removes old leftovers from the runner's work area and nothing that is still needed."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from agentkit.runnerproto import Layout
from agentkit.runnerwork import STALE_AGE_SECONDS, Workspace


@pytest.fixture
def ws(tmp_path: Path) -> Workspace:
    workspace = Workspace(Layout(tmp_path / "runner", tmp_path / "exchange"), {})
    workspace.prepare()
    return workspace


def age(path: Path) -> Path:
    before = time.time() - STALE_AGE_SECONDS - 60
    os.utime(path, (before, before), follow_symlinks=False)
    return path


def old_dir(path: Path) -> Path:
    (path / "build").mkdir(parents=True)
    (path / "build" / "out.txt").write_text("x", encoding="utf-8")
    return age(path)


def old_file(path: Path) -> Path:
    path.write_text("x", encoding="utf-8")
    return age(path)


def workspace_entries(ws: Workspace, name: str) -> list[Path]:
    work, outbox = ws.layout.work, ws.layout.outbox
    return [
        old_dir(work / name),
        old_dir(work / f"{name}.admin.git"),
        old_file(work / f"{name}.agents.json"),
        old_file(work / f"{name}.settings.json"),
        old_dir(outbox / f"{name}-specs"),
        old_file(outbox / f"{name}-developer.bundle"),
    ]


def test_old_leftovers_are_removed(ws: Workspace) -> None:
    entries = [*workspace_entries(ws, "T-1"), old_dir(ws.layout.work / "exec-0a1b2c")]
    (entries[0] / "build").chmod(0o500)  # build tools like read-only directories

    assert ws.sweep([]) == (len(entries), ())

    assert list(ws.layout.work.iterdir()) == []
    assert list(ws.layout.outbox.iterdir()) == []


def test_recent_entries_stay(ws: Workspace) -> None:
    (ws.layout.work / "exec-0a1b2c").mkdir()
    (ws.layout.outbox / "build-artifacts").mkdir()

    assert ws.sweep([]) == (0, ())

    assert (ws.layout.work / "exec-0a1b2c").exists()
    assert (ws.layout.outbox / "build-artifacts").exists()


@pytest.mark.parametrize("name", ["T-1", "release-1.0.0"])
def test_kept_workspaces_stay_however_old(ws: Workspace, name: str) -> None:
    entries = workspace_entries(ws, name)

    assert ws.sweep([name]) == (0, ())

    assert all(path.exists() for path in entries)


def test_a_kept_name_does_not_protect_longer_names(ws: Workspace) -> None:
    entries = workspace_entries(ws, "T-10")

    assert ws.sweep(["T-1"]) == (len(entries), ())


def test_symlinks_are_removed_but_never_followed(ws: Workspace, tmp_path: Path) -> None:
    outside = old_dir(tmp_path / "outside")
    link = ws.layout.work / "T-1"
    link.symlink_to(outside)
    age(link)
    clone = old_dir(ws.layout.work / "T-2")
    (clone / "link").symlink_to(outside)
    age(clone)

    assert ws.sweep([]) == (2, ())

    assert (outside / "build" / "out.txt").exists()


def test_an_undeletable_entry_is_reported_and_does_not_stop_the_others(
    ws: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck, other = old_dir(ws.layout.work / "T-1"), old_dir(ws.layout.work / "T-2")
    real_rmtree = shutil.rmtree

    def rmtree(path: Path, ignore_errors: bool = False) -> None:
        if path == stuck:  # a part goes, a container's file stays
            real_rmtree(path / "build")
        else:
            real_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(shutil, "rmtree", rmtree)

    assert ws.sweep([]) == (1, ("work/T-1",))
    assert not other.exists()

    monkeypatch.undo()
    assert ws.sweep([]) == (1, ())  # still old, so the next run tries again
    assert not stuck.exists()


def test_nothing_to_sweep_before_the_first_task(tmp_path: Path) -> None:
    assert Workspace(Layout(tmp_path / "runner", tmp_path / "exchange"), {}).sweep([]) == (0, ())


def make_bundle(ws: Workspace, tmp_path: Path, *files: str) -> None:
    source = tmp_path / "source"
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
        "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com",
    }  # fmt: skip
    ws.layout.exchange.mkdir()
    bundle = ws.layout.exchange / "x.bundle"
    source.mkdir()
    for name in files:
        (source / name).write_text("project\n", encoding="utf-8")
    for args in (
        ["init", "-q", "-b", "main", str(source)],
        *(["-C", str(source), "add", "-f", name] for name in files),
        ["-C", str(source), "commit", "-q", "--allow-empty", "-m", "x"],
        ["-C", str(source), "bundle", "create", "-q", str(bundle), "refs/heads/main"],
    ):
        subprocess.run(["git", *args], check=True, env=env)


def test_reusing_an_old_clone_makes_it_recent(ws: Workspace, tmp_path: Path) -> None:
    make_bundle(ws, tmp_path)
    clone = age(ws.sync_clone("infra-bootstrap", "x.bundle", "main"))

    ws.sync_clone("infra-bootstrap", "x.bundle", "main")

    assert ws.sweep([]) == (0, ())
    assert clone.exists()


def test_qa_logs_stay_out_of_git_and_do_not_outlive_a_run(ws: Workspace, tmp_path: Path) -> None:
    make_bundle(ws, tmp_path)
    clone = ws.sync_clone("T-1", "x.bundle", "main")
    log = clone / "qa-run.log"
    log.write_text("9 failed\n", encoding="utf-8")

    assert ws.git(clone, "status", "--porcelain").output == ""
    ws.sync_clone("T-1", "x.bundle", "main")
    assert not log.exists()
    assert (clone / ".git" / "info" / "exclude").read_text(encoding="utf-8").count("qa-run.log") == 1


def test_a_projects_own_file_with_a_log_name_is_kept(ws: Workspace, tmp_path: Path) -> None:
    make_bundle(ws, tmp_path, "dev-server.log")

    clone = ws.sync_clone("T-1", "x.bundle", "main")

    assert (clone / "dev-server.log").read_text(encoding="utf-8") == "project\n"

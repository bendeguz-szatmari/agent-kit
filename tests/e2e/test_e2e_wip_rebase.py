"""§11.3: WIP limit; rebase with a deliberate conflict (developer resolves it, or needs_human + MR comment)."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from harness import STATUS_NAME, Project, discord, git, task_md

from agentkit import db

pytestmark = pytest.mark.e2e


def test_wip_limit_stops_new_work_and_notifies_once(make_project: Callable[..., Project]) -> None:
    # Arrange
    project = make_project(
        {
            "T-0001-first.md": task_md("T-0001", "First", priority=1),
            "T-0002-second.md": task_md("T-0002", "Second", priority=2),
        },
        max_open_mrs=1,
    )

    # Act: run 1 opens one MR; runs 2 and 3 hit the WIP limit
    assert project.run() == 0
    assert project.task("T-0001").step == "review"
    assert project.run() == 0
    assert project.run() == 0

    # Assert
    assert project.agents.roles().count("po") == 1
    wip = project.sent("WIP limit reached")
    assert len(wip) == 1
    assert wip[0].target == "log"
    assert "1 agent MRs are open" in discord(wip[0])["embeds"][0]["description"]

    # Act: the MR is merged → the limit frees up and T-0002 starts
    project.forge.set_state(1, "merged", project.merge_into_main("feat/T-0001"))
    assert project.run() == 0
    assert project.task("T-0002").step == "review"


def _open_mr_then_conflicting_main(make_project: Callable[..., Project]) -> tuple[Project, str]:
    project = make_project({"T-0001-greeting.md": task_md("T-0001", "Greeting")})
    assert project.run() == 0
    assert project.task("T-0001").step == "review"
    old_head = project.origin_sha("refs/heads/feat/T-0001")
    # the human changes the same line of app.txt on main → rebase conflict
    project.commit_on_main({"app.txt": "human change\n"}, "human edits app.txt")
    return project, old_head


def test_rebase_conflict_resolved_by_developer(make_project: Callable[..., Project]) -> None:
    # Arrange
    project, old_head = _open_mr_then_conflicting_main(make_project)
    statuses_before = len(project.forge.statuses)

    # Act
    assert project.run() == 0

    # Assert: developer (rebase mode) + qa ran, branch rebased and force-pushed with lease
    assert project.agents.roles()[-2:] == ["developer", "qa"]
    assert "REBASE MAINTENANCE" in project.agents.calls[-2].prompt
    new_head = project.origin_sha("refs/heads/feat/T-0001")
    assert new_head != old_head
    main = project.origin_sha("refs/heads/main")
    assert git("merge-base", main, new_head, cwd=project.origin) == main  # rebased onto the new main
    assert git("show", f"{new_head}:app.txt", cwd=project.origin) == "resolved T-0001"
    lease = f"--force-with-lease=refs/heads/feat/T-0001:{old_head}"
    pushes = [argv for argv in project.runner.executed if "push" in argv and lease in argv]
    assert len(pushes) == 1
    new_statuses = project.forge.statuses[statuses_before:]
    assert [(s.sha, s.state, s.name) for s in new_statuses] == [(new_head, "success", STATUS_NAME)]
    row = project.task("T-0001")
    assert row.step == "review"
    assert row.head_sha == new_head
    assert project.forge.comments == []
    conn = db.open_db(project.paths.db)
    try:
        purposes = [(r.role, r.purpose) for r in reversed(db.runs_for(conn, "T-0001"))]
    finally:
        conn.close()
    assert purposes[-2:] == [("developer", "rebase"), ("qa", "rebase")]
    assert {purpose for _, purpose in purposes[:-2]} == {""}


def test_rebase_conflict_unresolved_needs_human_with_mr_comment(make_project: Callable[..., Project]) -> None:
    # Arrange
    project, old_head = _open_mr_then_conflicting_main(make_project)
    project.agents.rebase.extend(["give_up"])

    # Act
    assert project.run() == 0

    # Assert: needs_human, MR comment @mentioning the reviewer, nothing pushed
    row = project.task("T-0001")
    assert row.step == "needs_human"
    assert row.blocked_from_step == "review"
    assert project.origin_sha("refs/heads/feat/T-0001") == old_head
    ((iid, body),) = project.forge.comments
    assert iid == row.mr_iid
    assert body.startswith("@alice ")
    assert "rebase" in body
    assert "automatic rebase failed" in body
    (delivery,) = project.sent("needs human")
    assert discord(delivery)["embeds"][0]["url"] == row.mr_url
    # the local branch is back at the pushed head and the runner's clone was discarded
    assert git("rev-parse", "refs/heads/feat/T-0001", cwd=project.root) == old_head
    assert not (project.runner_clone / "T-0001").exists()

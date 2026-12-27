"""§11.3 release flow + §11.5a secrets preflight: milestone → release MR → tag → build → staging → production."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from harness import AGENT_EMAIL, STATUS_NAME, Project, agentctl, discord, git, real_deploy_for, task_md

from agentkit import db
from agentkit.deploy import DeployError, session
from agentkit.deploystate import dev_config
from agentkit.pm import Decision, Mode, pm_decision
from agentkit.releaseflow import advance_all
from agentkit.secrets import provision_fingerprint

pytestmark = pytest.mark.e2e

VERSION = "1.0.0"
TAG = "v1.0.0"
BACKLOG = {"T-0001-greeting.md": task_md("T-0001", "Greeting", status="done", milestone=VERSION)}


def _record_provisioned(project: Project, *environments: str) -> None:
    """What `agentctl provision <env>` records after a successful run (the real one needs sudo + hosts)."""
    ctx = project.ctx()
    try:
        fingerprint = provision_fingerprint(ctx.git, ctx.profile, f"refs/tags/{TAG}")
        sha = ctx.git.tag_commit(TAG)
        for env in environments:
            db.add_provision(ctx.conn, db.ProvisionRow(env, TAG, sha, fingerprint, ctx.now()))
    finally:
        ctx.conn.close()


def _drive_to_tagged(project: Project) -> str:
    # run 1: milestone complete → release-manager → gate → push → release MR
    assert project.run() == 0
    rel = project.release(VERSION)
    assert rel.step == "release_mr_open"
    (created,) = project.forge.created
    assert created["source"] == f"release/{VERSION}"
    assert created["reviewer"] == "alice"
    assert "Release 1.0.0 notes" in created["description"]
    release_head = project.origin_sha(f"refs/heads/release/{VERSION}")
    assert git("show", "-s", "--format=%ae", release_head, cwd=project.origin) == AGENT_EMAIL
    assert [(s.sha, s.state, s.name) for s in project.forge.statuses] == [(release_head, "success", STATUS_NAME)]

    # the human merges the release MR; run 2 → awaiting_tag (+ notification)
    merge_sha = project.merge_into_main(f"release/{VERSION}")
    project.forge.set_state(rel.mr_iid or 0, "merged", merge_sha)
    assert project.run() == 0
    assert project.release(VERSION).step == "awaiting_tag"
    assert project.sent("create the tag")

    # `agentctl release tag` (human): annotated tag on the merge commit, pushed, GitLab release created
    assert agentctl(project, "release", "tag", VERSION, "--yes") == 0
    assert project.release(VERSION).step == "tagged"
    assert git("rev-parse", f"{TAG}^{{commit}}", cwd=project.origin) == merge_sha
    assert git("for-each-ref", "--format=%(taggeremail)", f"refs/tags/{TAG}", cwd=project.origin) == (
        "<human@example.com>"
    )
    assert project.forge.releases == [(TAG, f"Release {VERSION}", "Release 1.0.0 notes\n")]
    return merge_sha


@pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="needs ansible-playbook")
def test_release_flow_same_artifact_on_staging_and_production(
    make_project: Callable[..., Project], tmp_path_factory: pytest.TempPathFactory
) -> None:
    # Arrange
    project = make_project(BACKLOG)
    project.agents.deploy_hook = real_deploy_for(project.root)
    tag_sha = _drive_to_tagged(project)
    _record_provisioned(project, "staging", "production")
    statuses_before = len(project.forge.statuses)

    # Act: run 3 → gate on tag → build → staging deploy → awaiting production approval
    assert project.run() == 0

    # Assert: gate on the tag reported to GitLab, artifact built, staging deployed
    tag_statuses = [(s.sha, s.state) for s in project.forge.statuses[statuses_before:]]
    assert tag_statuses == [(tag_sha, "running"), (tag_sha, "success")]
    rel = project.release(VERSION)
    assert rel.step == "awaiting_production"
    manifest = json.loads((project.paths.artifacts / VERSION / "manifest.json").read_text(encoding="utf-8"))
    assert (manifest["tag"], manifest["commit_sha"]) == (TAG, tag_sha)
    assert (project.paths.artifacts / VERSION / "web" / "VERSION").read_text(encoding="utf-8") == "1.0.0\n"
    assert [c.prompt.count("`staging`") for c in project.agents.calls if c.role == "deployer"] == [1]
    deployer_prompt = next(c.prompt for c in project.agents.calls if c.role == "deployer")
    assert "`sudo -n -u deploy /usr/local/bin/agentkit-deploy`" in deployer_prompt  # profile default user
    approval_needed = project.sent("is on staging")
    assert len(approval_needed) == 1
    assert discord(approval_needed[0])["content"] == "<@123>"  # high severity → @mention
    assert discord(approval_needed[0])["allowed_mentions"] == {"parse": [], "users": ["123"]}

    # production refused without approval: by the orchestrator (no deployer run) and by agentkit-deploy itself
    assert project.run() == 0
    assert project.release(VERSION).step == "awaiting_production"
    assert [c.role for c in project.agents.calls].count("deployer") == 1
    with pytest.raises(DeployError, match="not approved"), session(dev_config(project.root)) as deployer:
        deployer.deploy("production", VERSION, check=False)

    # Act: `agentctl approve-production` (human commit on main), next run deploys production
    assert agentctl(project, "approve-production", VERSION, "--yes") == 0
    approver = git("log", "-1", "--format=%ae", "main", "--", f"releases/approvals/{VERSION}-production",
                   cwd=project.origin)  # fmt: skip
    assert approver == "human@example.com"
    assert project.run() == 0

    # Assert: released, the same manifest checksum deployed to both environments
    rel = project.release(VERSION)
    assert rel.step == "released"
    conn = db.open_db(project.paths.db)
    try:
        rows = db.deployments(conn)
    finally:
        conn.close()
    runs = [d for d in rows if d.action == "run" and d.result != "started"]
    assert [d.result for d in rows if d.action == "run"] == ["started", "success", "started", "success"]
    assert db.interrupted_deployments(rows) == []
    assert [(d.environment, d.version, d.result) for d in runs] == [
        ("staging", VERSION, "success"),
        ("production", VERSION, "success"),
    ]
    assert {d.manifest_sha256 for d in runs} == {rel.artifact_manifest_sha256}
    deployed = project.tmp / "dummy-target" / "current"
    assert (deployed / "web" / "VERSION").read_text(encoding="utf-8") == "1.0.0\n"
    assert [tag for tag, _ in project.forge.release_updates] == [TAG, TAG]  # deploy reports attached


def test_release_held_at_built_when_secret_missing(make_project: Callable[..., Project]) -> None:
    # Arrange: staging's vault index lacks vault_db_password from secrets.schema.yml
    project = make_project(BACKLOG, vault_index_envs=("production",))
    project.agents.deploy_hook = real_deploy_for(project.root)
    _drive_to_tagged(project)
    _record_provisioned(project, "staging", "production")

    # Act
    assert project.run() == 0
    assert project.run() == 0

    # Assert: built, but no deploy; needs_human with the exact agentctl command (deduplicated)
    assert project.release(VERSION).step == "built"
    assert "deployer" not in project.agents.roles()
    (held,) = project.sent("staging deploy on hold")
    assert held.target == "alerts"
    assert "`agentctl secrets set staging vault_db_password`" in discord(held)["embeds"][0]["description"]


def test_secret_set_after_tagging_unblocks_held_release(make_project: Callable[..., Project]) -> None:
    # Arrange: release held at built because staging's vault index lacks a schema secret
    project = make_project(BACKLOG, vault_index_envs=("production",))
    project.agents.deploy_hook = real_deploy_for(project.root)
    _drive_to_tagged(project)
    _record_provisioned(project, "staging", "production")
    assert project.run() == 0
    assert project.release(VERSION).step == "built"

    # Act: the human runs `agentctl secrets set staging ...` AFTER tagging (simulated: commit on main)
    project.commit_on_main(
        {"deploy/ansible/group_vars/staging/vault.index": "# names only\nvault_db_password\n"},
        "chore(secrets): set vault_db_password for staging",
    )
    assert project.run() == 0

    # Assert: vault state is read from the default branch, so the release proceeds to staging
    assert project.release(VERSION).step in ("awaiting_production", "on_staging")
    assert "deployer" in project.agents.roles()


def test_every_failed_build_sends_a_message(make_project: Callable[..., Project]) -> None:
    """Resumed and failed again within the 6-hour repeat limit: the second failure is sent too."""
    project = make_project(BACKLOG)
    _drive_to_tagged(project)
    assert project.profile.build is not None
    broken = project.profile.build.model_copy(update={"command": "exit 1"})
    project.profile = project.profile.model_copy(update={"build": broken})

    assert project.run() == 0
    assert project.release(VERSION).step == "build_failed"
    assert project.run() == 0  # still failed: no repeat
    assert len(project.sent("build failed")) == 1

    assert agentctl(project, "resume", "release", VERSION) == 0
    assert project.run() == 0

    assert len(project.sent("build failed")) == 2


def test_a_deploy_waits_while_the_usage_limit_is_reached(make_project: Callable[..., Project]) -> None:
    # Arrange: a tagged, provisioned release; another run hits the limit while this one is working
    project = make_project(BACKLOG)
    _drive_to_tagged(project)
    _record_provisioned(project, "staging")
    ctx = project.ctx()
    try:
        decision: Decision = pm_decision(ctx)
        assert decision.mode is Mode.NORMAL
        until = datetime.now(UTC) + timedelta(hours=1)
        project.paths.pause_until.write_text(until.isoformat() + "\n", encoding="utf-8")

        # Act: from built, and from a deploy step that a killed run left behind
        advance_all(ctx, decision)
        rel = project.release(VERSION)
        assert rel.step == "built"
        db.update_release(ctx.conn, rel, ctx.now(), step="deploying_staging")
        advance_all(ctx, decision)
    finally:
        ctx.conn.close()

    # Assert: still waiting, not failed
    assert project.release(VERSION).step == "deploying_staging"
    assert "deployer" not in project.agents.roles()
    assert not project.sent("failed")

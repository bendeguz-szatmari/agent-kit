"""E2E harness: temp project with a local bare origin, fake GitLab, scripted stub agents, git helpers."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from agentkit import cli, db
from agentkit.agents import LIMITED, AgentRequest, AgentResult
from agentkit.backlog import Status, with_status
from agentkit.clock import iso
from agentkit.context import Ctx
from agentkit.deploy import DeployError, session
from agentkit.deploystate import dev_config
from agentkit.forge import ForgeError, MergeRequest, ReviewFeedback
from agentkit.notify import Delivery, RecordingChannel, discord_payload
from agentkit.orchestrator import make_ctx, run_once
from agentkit.paths import ProjectPaths
from agentkit.procs import SubprocessRunner
from agentkit.profile import Profile, validate_project
from agentkit.runner import LocalRunnerTransport
from agentkit.runnerconfig import local_layout
from agentkit.runnerexec import ResultBackend

KIT_ROOT = Path(__file__).resolve().parents[2]
HUMAN_NAME, HUMAN_EMAIL = "Human Dev", "human@example.com"
AGENT_NAME, AGENT_EMAIL = "agent-kit", "agent@example.com"
STATUS_NAME = "agentkit/gate"
WEB = "https://gitlab.example.com/group/demo"
RUNTIME_DIRS = ("state", "work", "logs", "artifacts", "reports", "deploy-results", "runner", "exchange")
GITIGNORE = "".join(f".agents/{name}/\n" for name in RUNTIME_DIRS)
DOMAIN = "# Domain\n\nA tiny demo product used by agent-kit's end-to-end tests.\n"


class Killed(BaseException):
    """Simulates the orchestrator process dying (not an Exception, so nothing catches it)."""


# --- git helpers ---------------------------------------------------------------------------------------


def git(*args: str, cwd: Path, env: dict[str, str] | None = None, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {cwd}:\n{result.stdout}\n{result.stderr}")
    return result.stdout.strip()


def identity_env(name: str, email: str) -> dict[str, str]:
    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }


def task_md(task_id: str, title: str, status: str = "todo", priority: int = 1, milestone: str = "") -> str:
    return (
        f"---\nid: {task_id}\ntitle: {title}\ntype: feature\nstatus: {status}\npriority: {priority}\n"
        f"milestone: {milestone}\ndepends_on: []\nareas: [core]\n---\n\n## What and why\n\n{title}.\n\n"
        "## Notes\n\n\n## Clarifications\n"
    )


def profile_dict(vault_password_file: Path, max_open_mrs: int = 3, forge: str = "gitlab") -> dict[str, Any]:
    raw: dict[str, Any] = {
        "project": {"name": "demo", "description": "Demo project for e2e tests.", "repo_default_branch": "main"},
        "forge": "gitlab",
        "gitlab": {
            "offering": "self-managed",
            "host": "gitlab.example.com",
            "tier": "free",
            "auth_mode": "project_token",
            "project_path": "group/demo",
            "human_reviewer": "alice",
        },
        "git": {"agent_name": AGENT_NAME, "agent_email": AGENT_EMAIL},
        "stack": {
            "languages": ["shell"],
            "backend": {"framework": "none"},
            "frontend": {"framework": "none"},
            "database": {"engine": "none", "orm_or_driver": "none", "migrations": "none"},
            "build_tool": "bash",
            "testing": {"unit": "test", "e2e": "none"},
            "commands": {
                "install": "true",
                "build": "true",
                "lint": "test ! -f FAIL_LINT",
                "test_unit": "test ! -f FAIL_UNIT",
            },
        },
        "gate": {"steps": ["lint", "test_unit"], "timeout_minutes": 5, "status_name": STATUS_NAME},
        "build": {
            "command": "mkdir -p dist && cp app.txt dist/app.txt && echo {version} > dist/VERSION",
            "artifacts": [{"path": "dist", "name": "web"}],
            "timeout_minutes": 5,
        },
        "deploy": {
            "playbook_dir": "deploy/ansible",
            "playbooks": {
                "deploy": "test/dummy-test.yml",
                "rollback": "test/rollback-dummy.yml",
                "provision": "provision.yml",
            },
            "environments": {
                "staging": {"inventory": "test/inventory.yml", "approval": "auto", "smoke_check": "true"},
                "production": {"inventory": "test/inventory.yml", "approval": "human", "smoke_check": "true"},
            },
            "targets": {
                "os": "debian-12",
                "hosts": {"staging": [{"host": "localhost"}], "production": [{"host": "localhost"}]},
                "tls": "none",
            },
            "vault_password_file": str(vault_password_file),
            "ssh_user": "deploy",
        },
        "budget": {"usage_source": "none", "max_qa_retries": 3, "max_tasks_per_run": 1},
        "workflow": {"max_open_mrs": max_open_mrs},
        "notifications": {"channel": "discord", "discord": {"mention_user_id": "123"}},
    }
    if forge == "github":
        del raw["gitlab"]
        raw["forge"] = "github"
        raw["github"] = {"repository": "group/demo", "bot_username": "demo-agent", "human_reviewer": "alice"}
    return raw


# --- fake GitLab -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class StatusCall:
    sha: str
    state: str
    name: str
    description: str
    ref: str


@dataclass
class FakeForge:
    """Satisfies the ForgeApi protocol in memory and records every call."""

    mrs: dict[int, MergeRequest] = field(default_factory=dict)
    created: list[dict[str, str]] = field(default_factory=list)
    statuses: list[StatusCall] = field(default_factory=list)
    comments: list[tuple[int, str]] = field(default_factory=list)
    closed: list[int] = field(default_factory=list)
    releases: list[tuple[str, str, str]] = field(default_factory=list)
    release_updates: list[tuple[str, str]] = field(default_factory=list)
    uploads: list[tuple[str, bytes]] = field(default_factory=list)
    feedback: list[tuple[int, ReviewFeedback]] = field(default_factory=list)
    fail_comments: bool = False

    def create_mr(self, source: str, target: str, title: str, description: str, reviewer: str) -> MergeRequest:
        iid = len(self.mrs) + 1
        mr = MergeRequest(iid, f"{WEB}/-/merge_requests/{iid}", "opened", source)
        self.mrs[iid] = mr
        self.created.append(
            {"source": source, "target": target, "title": title, "description": description, "reviewer": reviewer}
        )
        return mr

    def get_mr(self, iid: int) -> MergeRequest:
        return self.mrs[iid]

    def find_open_mr(self, source: str) -> MergeRequest | None:
        return next((m for m in self.mrs.values() if m.source_branch == source and m.state == "opened"), None)

    def close_mr(self, iid: int) -> None:
        self.closed.append(iid)
        self.mrs[iid] = replace(self.mrs[iid], state="closed")

    def comment_mr(self, iid: int, body: str) -> None:
        if self.fail_comments:
            raise ForgeError("comment refused", 500)
        self.comments.append((iid, body))

    def review_feedback(self, iid: int) -> list[ReviewFeedback]:
        return [f for mr, f in self.feedback if mr == iid]

    def set_status(
        self, sha: str, state: str, name: str, description: str, ref: str = "", target_url: str = ""
    ) -> None:
        self.statuses.append(StatusCall(sha, state, name, description, ref))

    def create_release(self, tag: str, name: str, description: str) -> None:
        self.releases.append((tag, name, description))

    def update_release(self, tag: str, description: str) -> None:
        self.release_updates.append((tag, description))

    def upload(self, name: str, content: bytes) -> str | None:
        self.uploads.append((name, content))
        return f"![{name}](/uploads/{len(self.uploads)}/{name})"

    # test controls
    def review(self, iid: int, body: str, *, author: str = "alice", minutes_ago: int = 60) -> None:
        created = iso(datetime.now(UTC) - timedelta(minutes=minutes_ago))
        self.feedback.append((iid, ReviewFeedback(f"note:{len(self.feedback) + 1}", author, body, created)))

    def set_state(self, iid: int, state: str, merge_commit_sha: str = "") -> None:
        self.mrs[iid] = replace(self.mrs[iid], state=state, merge_commit_sha=merge_commit_sha)

    def mr_for(self, source: str) -> MergeRequest:
        return next(m for m in self.mrs.values() if m.source_branch == source)


# --- stub agents ------------------------------------------------------------------------------------------

CANDIDATE_RE = re.compile(r"^- (T-\d{4,}) ", re.MULTILINE)
ENV_RE = re.compile(r"environment `([a-z0-9_-]+)`")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _rebase_in_progress(cwd: Path) -> bool:
    for name in ("rebase-merge", "rebase-apply"):
        path = Path(git("rev-parse", "--git-path", name, cwd=cwd))
        if (path if path.is_absolute() else cwd / path).exists():
            return True
    return False


@dataclass
class StubAgents:
    """AgentRunner stub: writes the files each role is expected to write and returns a STATUS.

    Per-role plans are queues; when a queue is empty the default (happy) behaviour is used.
    """

    architect: deque[str] = field(default_factory=deque)  # ok | blocked | infra_request
    developer: deque[str] = field(
        default_factory=deque
    )  # ok|fail_lint|fail|partial|partial_notes|kill|blocked|blocked_silent|blocked_approval|forge_approval|build_config|edit_design|mr_text
    qa: deque[str] = field(default_factory=deque)  # PASS | FAIL
    rebase: deque[str] = field(default_factory=deque)  # resolve | give_up
    po: deque[str] = field(default_factory=deque)  # ok | wrong_path | blocked | blocked_no_story
    deploy_hook: Callable[[AgentRequest], AgentResult] | None = None
    during_rework: Callable[[], None] | None = None  # what the human does while the developer reworks
    limit: deque[str] = field(default_factory=deque)  # roles whose next run is cut off by the usage limit
    calls: list[AgentRequest] = field(default_factory=list)

    def roles(self) -> list[str]:
        return [c.role for c in self.calls]

    def run(self, request: AgentRequest) -> AgentResult:
        self.calls.append(request)
        if self.limit and self.limit[0] == request.role:
            self.limit.popleft()
            if request.role == "developer" and not _rebase_in_progress(request.cwd):
                _write(request.cwd / "src" / "half.txt", "unfinished\n")
            return AgentResult(LIMITED, "", rate_limited_until=datetime.now(UTC) + timedelta(hours=2))
        handler = getattr(self, f"_{request.role}")
        result: AgentResult = handler(request)
        return result

    def _commit(self, request: AgentRequest, message: str) -> None:
        env = dict(request.env)
        git("add", "-A", cwd=request.cwd)
        if git("status", "--porcelain", cwd=request.cwd):
            git("commit", "-q", "-m", message, cwd=request.cwd, env=env)

    @staticmethod
    def _kit(request: AgentRequest) -> Path:
        """Where agent-kit's files are: the clone in-repo, its .agentkit/ snapshot in admin repo mode."""
        admin = dict(request.env).get("AGENTKIT_ADMIN_DIR", "")
        return request.cwd / admin if admin else request.cwd

    def _po(self, request: AgentRequest) -> AgentResult:
        match = CANDIDATE_RE.search(request.prompt)
        if match is None:
            return AgentResult("BLOCKED", "no candidates")
        task_id = match.group(1)
        mode = self.po.popleft() if self.po else "ok"
        specs = self._kit(request) / "specs"
        if mode.startswith("blocked"):
            _write(specs / task_id / "open-questions.md", "# Open questions\n\n1. Formal or casual greeting?\n")
        if mode == "blocked_no_story":
            return AgentResult("BLOCKED", "Formal or casual greeting?", selected=task_id)
        _write(
            specs / (request.task if mode == "wrong_path" else task_id) / "story.md",
            f'---\ntask: {task_id}\nsummary: "Adds a greeting: hello."\nareas: [core]\n---\n\n# Story {task_id}\n\n'
            f"## Goal\nUsers are greeted by name.\n\n## Scope\n- selection run {len(self.calls)}\n",
        )
        if mode == "blocked":
            return AgentResult("BLOCKED", "Formal or casual greeting?", selected=task_id)
        return AgentResult("DONE", "story written", selected=task_id)

    def _architect(self, request: AgentRequest) -> AgentResult:
        spec = self._kit(request) / "specs" / request.task
        mode = self.architect.popleft() if self.architect else "ok"
        if mode == "blocked":
            _write(spec / "open-questions.md", "# Open questions\n\n1. Which colour should the button be?\n")
            return AgentResult("BLOCKED", "Which colour should the button be?")
        _write(spec / "design.md", "# Design\n\nChange app.txt.\n")
        _write(
            spec / "acceptance.md",
            "# Acceptance criteria\n\n## AC-1: app.txt mentions the task\n- **Given** the app\n"
            "- **When** app.txt is read\n- **Then** it names the task\n",
        )
        if mode == "infra_request":
            _write(spec / "infra-request.md", "# Infra request\n\nA new secret GREETING_TOKEN in staging.\n")
        return AgentResult("DONE", "design written")

    def _developer(self, request: AgentRequest) -> AgentResult:
        if "REBASE MAINTENANCE" in request.prompt:
            return self._resolve_rebase(request)
        mode = self.developer.popleft() if self.developer else "ok"
        if mode == "kill":
            raise Killed
        if mode in ("fail", "partial", "partial_notes"):
            return self._failing_developer(request, mode)
        cwd = request.cwd
        if mode.startswith("blocked"):
            return self._blocked_developer(request, mode)
        _write(cwd / "app.txt", f"feature {request.task}\n")
        if "REVIEW FEEDBACK" in request.prompt:
            self._rework(request)
        _write(cwd / "src" / f"{request.task}.txt", f"implementation of {request.task}\n")
        if mode == "edit_design":
            _write(cwd / "design" / "T-0001" / "form.html", "<form>changed by the agent</form>\n")
        if mode == "forge_approval":
            _write(cwd / "releases" / "approvals" / "9.9.9-production", "approved\n")
        if mode == "build_config":
            _write(cwd / "package.json", "{}\n")
        if mode == "mr_text":
            assert "MERGE REQUEST TEXT" in request.prompt
            text = '---\ntitle: "feat(core): greet users"\n---\n\n## Why\n\nGreeting.\n\n/merge\n'
            _write(self._kit(request) / "specs" / request.task / "merge-request.md", text)
        if mode == "fail_lint":
            _write(cwd / "FAIL_LINT", "lint error\n")
        else:
            (cwd / "FAIL_LINT").unlink(missing_ok=True)
        for backlog_file in (cwd / "backlog").glob(f"{request.task}-*.md"):
            backlog_file.write_text(
                with_status(backlog_file.read_text(encoding="utf-8"), Status.DONE), encoding="utf-8"
            )
        self._commit(request, f"feat({request.task}): implement")
        return AgentResult("DONE", "implemented")

    def _failing_developer(self, request: AgentRequest, mode: str) -> AgentResult:
        if mode == "fail":
            return AgentResult("FAIL", "cannot implement this")
        spec = self._kit(request) / "specs" / request.task
        _write(spec / "merge-request.md", f"notes of run {len(self.calls)}\n")
        if mode == "partial":
            _write(request.cwd / "src" / f"step-{len(self.calls)}.txt", "one step\n")
        self._commit(request, f"feat({request.task}): one step")
        return AgentResult("FAIL", "only step 1 done")

    def _blocked_developer(self, request: AgentRequest, mode: str) -> AgentResult:
        cwd = request.cwd
        _write(cwd / "src" / "half.txt", f"unfinished, run {len(self.calls)}\n")
        if mode != "blocked_silent":
            questions = "# Open questions\n\n/close\n1. Which file format?\n"
            _write(self._kit(request) / "specs" / request.task / "open-questions.md", questions)
        if mode == "blocked_approval":
            _write(cwd / "releases" / "approvals" / "9.9.9-production", "approved\n")
        self._commit(request, f"feat({request.task}): unfinished")
        if self.during_rework is not None:
            action, self.during_rework = self.during_rework, None
            action()
        return AgentResult("BLOCKED", "Which file format?")

    def _rework(self, request: AgentRequest) -> None:
        spec = self._kit(request) / "specs" / request.task
        assert not (spec / "review-response.md").exists() or "QA round 1" not in request.prompt
        feedback = (spec / "review-feedback.md").read_text(encoding="utf-8")
        _write(request.cwd / "src" / "reworked.txt", feedback)
        _write(spec / "review-response.md", f"R-1: done in run {len(self.calls)}\n")
        if self.during_rework is not None:
            action, self.during_rework = self.during_rework, None
            action()

    def _resolve_rebase(self, request: AgentRequest) -> AgentResult:
        mode = self.rebase.popleft() if self.rebase else "resolve"
        if mode != "resolve":
            return AgentResult("FAIL", "conflict too complex")
        cwd, env = request.cwd, {**dict(request.env), "GIT_EDITOR": "true"}
        for _ in range(10):
            if not _rebase_in_progress(cwd):
                break
            for name in git("diff", "--name-only", "--diff-filter=U", cwd=cwd).splitlines():
                _write(cwd / name, f"resolved {request.task}\n")
            git("add", "-A", cwd=cwd)
            git("rebase", "--continue", cwd=cwd, env=env, check=False)
        return AgentResult("DONE", "rebase resolved")

    def _qa(self, request: AgentRequest) -> AgentResult:
        verdict = self.qa.popleft() if self.qa else "PASS"
        _write(
            self._kit(request) / "specs" / request.task / "qa-report.md",
            f"{verdict}\n# QA report\n\n## Results per criterion\n| Criterion | Result | Test(s) | Evidence |\n"
            f"|---|---|---|---|\n| AC-1 | {verdict.lower()} | e2e | stub |\n",
        )
        if "Design material for this task" in request.prompt:
            _write(self._kit(request) / "specs" / request.task / "screenshots" / "AC-1-form.png", "fake png\n")
        return AgentResult("DONE", f"qa {verdict}")

    def _infra(self, request: AgentRequest) -> AgentResult:
        if "REVIEW FEEDBACK" in request.prompt:
            self._rework(request)
        _write(self._kit(request) / "specs" / request.task / "infra-notes.md", "# Infra notes\n\nNothing.\n")
        return AgentResult("DONE", "infra-check green")

    def _release_manager(self, request: AgentRequest) -> AgentResult:
        version = request.task.removeprefix("release-")
        _write(request.cwd / "CHANGELOG.md", f"# Changelog\n\n## {version}\n\n- T-0001\n")
        notes = self._kit(request) / "specs" / f"release-{version}" / "release-notes.md"
        _write(notes, f"Release {version} notes\n")
        return AgentResult("DONE", "release prepared")

    def _deployer(self, request: AgentRequest) -> AgentResult:
        if self.deploy_hook is None:
            return AgentResult("FAIL", "no deploy hook")
        return self.deploy_hook(request)


def real_deploy_for(project_root: Path) -> Callable[[AgentRequest], AgentResult]:
    """Deployer stub calling the real agentkit-deploy logic (Deployer) like `agentkit-deploy run`.

    The agent runs in the runner's clone; agentkit-deploy itself reads the orchestrator's project (as the
    deploy user does through its ACL), so the stub is bound to the project root.
    """

    def deploy(request: AgentRequest) -> AgentResult:
        match = ENV_RE.search(request.prompt)
        assert match is not None, request.prompt
        environment, version = match.group(1), request.task.removeprefix("release-")
        try:
            with session(dev_config(project_root)) as deployer:
                code = deployer.deploy(environment, version, check=False)
        except DeployError as exc:
            return AgentResult("FAIL", str(exc))
        report = StubAgents._kit(request) / ".agents" / "reports" / f"deploy-{environment}-{version}.md"
        _write(report, f"# Deploy {version} to {environment}\n\nexit {code}\n")
        return AgentResult("DONE" if code == 0 else "FAIL", f"deploy exit {code}")

    return deploy


def pin_dummy_target(playbook_dir: Path, target: Path) -> None:
    """agentkit-deploy passes no caller env to ansible, so the dummy inventory gets a literal target dir."""
    inventory = playbook_dir / "test" / "inventory.yml"
    text = inventory.read_text(encoding="utf-8")
    pinned = text.replace("\"{{ lookup('ansible.builtin.env', 'AGENTKIT_DUMMY_TARGET_DIR') }}\"", f'"{target}"')
    assert pinned != text, "dummy inventory format changed"
    inventory.write_text(pinned, encoding="utf-8")


def discord(delivery: Delivery) -> dict[str, Any]:
    """The Discord payload of a recorded delivery (the e2e profiles mention user 123)."""
    return discord_payload(delivery, "123")


# --- project -----------------------------------------------------------------------------------------------


@dataclass
class Project:
    tmp: Path
    root: Path
    origin: Path
    human: Path
    profile: Profile
    forge: FakeForge = field(default_factory=FakeForge)
    agents: StubAgents = field(default_factory=StubAgents)
    channel: RecordingChannel = field(default_factory=RecordingChannel)
    runner: SubprocessRunner = field(default_factory=SubprocessRunner)
    admin_hub: Path | None = None  # admin repo mode: the hub the project root (the admin checkout) clones

    @property
    def paths(self) -> ProjectPaths:
        return ProjectPaths(self.root)

    @property
    def transport(self) -> LocalRunnerTransport:
        """Agents and repo code go through the runner exchange (bundles), in-process with stub agents."""
        return LocalRunnerTransport(local_layout(self.root), ResultBackend(self.agents))

    @property
    def runner_clone(self) -> Path:
        return local_layout(self.root).work

    def ctx(self) -> Ctx:
        return make_ctx(
            self.paths,
            self.profile,
            runner=self.runner,
            forge=self.forge,
            transport=self.transport,
            channel=self.channel,
        )

    def run(self) -> int:
        ctx = self.ctx()
        try:
            return run_once(ctx)
        finally:
            ctx.conn.close()

    def task(self, task_id: str) -> db.TaskRow:
        conn = db.open_db(self.paths.db)
        try:
            row = db.get_task(conn, task_id)
        finally:
            conn.close()
        assert row is not None, f"{task_id} not in the pipeline"
        return row

    def release(self, version: str) -> db.ReleaseRow:
        conn = db.open_db(self.paths.db)
        try:
            rel = db.get_release(conn, version)
        finally:
            conn.close()
        assert rel is not None
        return rel

    def origin_sha(self, ref: str) -> str:
        return git("rev-parse", ref, cwd=self.origin)

    def sent(self, event_title_part: str = "") -> list[Delivery]:
        return [d for d in self.channel.sent if event_title_part in d.message.title]

    def commit_on_main(
        self, files: dict[str, str], message: str, *, name: str = HUMAN_NAME, email: str = HUMAN_EMAIL
    ) -> str:
        """Commit on the default branch of origin from a separate clone (as the human by default)."""
        git("fetch", "-q", "origin", cwd=self.human)
        git("checkout", "-q", "-B", "main", "origin/main", cwd=self.human)
        for rel, text in files.items():
            _write(self.human / rel, text)
        git("add", "-A", cwd=self.human)
        git("commit", "-q", "-m", message, cwd=self.human, env=identity_env(name, email))
        git("push", "-q", "origin", "main", cwd=self.human)
        return git("rev-parse", "HEAD", cwd=self.human)

    def commit_on_branch(self, branch: str, files: dict[str, str], message: str) -> str:
        """The human commits to a pushed task branch."""
        git("fetch", "-q", "origin", cwd=self.human)
        git("checkout", "-q", "-B", branch, f"origin/{branch}", cwd=self.human)
        for rel, text in files.items():
            _write(self.human / rel, text)
        git("add", "-A", cwd=self.human)
        git("commit", "-q", "-m", message, cwd=self.human, env=identity_env(HUMAN_NAME, HUMAN_EMAIL))
        git("push", "-q", "origin", branch, cwd=self.human)
        return git("rev-parse", "HEAD", cwd=self.human)

    def read_main(self, rel: str) -> str:
        return git("show", f"main:{rel}", cwd=self.origin)

    def read_admin(self, rel: str) -> str | None:
        assert self.admin_hub is not None
        return git("show", f"main:{rel}", cwd=self.admin_hub, check=False) or None

    def merge_into_main(self, branch: str) -> str:
        """Simulate the human merging an MR in GitLab: a merge commit on main in origin."""
        git("fetch", "-q", "origin", cwd=self.human)
        git("checkout", "-q", "-B", "main", "origin/main", cwd=self.human)
        git("merge", "-q", "--no-ff", f"origin/{branch}", "-m", f"Merge branch '{branch}'", cwd=self.human,
            env=identity_env(HUMAN_NAME, HUMAN_EMAIL))  # fmt: skip
        git("push", "-q", "origin", "main", cwd=self.human)
        return git("rev-parse", "HEAD", cwd=self.human)


def create_project(
    tmp: Path,
    backlog: dict[str, str],
    *,
    max_open_mrs: int = 3,
    vault_index_envs: tuple[str, ...] = ("staging", "production"),
    forge: str = "gitlab",
    deploy: bool = True,
    deploy_code: bool = True,
) -> Project:
    vault_password = tmp / "vault-password"
    vault_password.write_text("dummy-vault-password\n", encoding="utf-8")
    raw = profile_dict(vault_password, max_open_mrs=max_open_mrs, forge=forge)
    if not deploy:
        del raw["build"], raw["deploy"]
    profile = Profile.model_validate(raw)

    origin = tmp / "origin.git"
    git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp)
    seed = tmp / "seed"
    git("init", "-q", "-b", "main", str(seed), cwd=tmp)
    _write(seed / ".agents" / "profile.yaml", yaml.safe_dump(raw, sort_keys=False))
    _write(seed / ".agents" / "domain.md", DOMAIN)
    _write(seed / ".gitignore", GITIGNORE)
    _write(seed / "app.txt", "base\n")
    for name, text in backlog.items():
        _write(seed / "backlog" / name, text)
    if deploy and deploy_code:
        _seed_ansible(seed, vault_index_envs)
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "initial", cwd=seed, env=identity_env(HUMAN_NAME, HUMAN_EMAIL))
    git("push", "-q", str(origin), "main", cwd=seed)

    root = tmp / "project"
    git("clone", "-q", str(origin), str(root), cwd=tmp)
    human = tmp / "human"
    git("clone", "-q", str(origin), str(human), cwd=tmp)
    project = Project(tmp=tmp, root=root, origin=origin, human=human, profile=profile)
    project.paths.ensure_runtime_dirs()
    validated, problems = validate_project(project.paths)
    assert validated is not None, problems
    return project


def agentctl(project: Project, *args: str) -> int:
    return cli.main(["--project", str(project.root), *args])


def _seed_ansible(seed: Path, vault_index_envs: tuple[str, ...]) -> None:
    ansible = seed / "deploy" / "ansible"
    shutil.copytree(KIT_ROOT / "templates" / "ansible", ansible)
    (ansible / "requirements.yml").unlink()  # the dummy playbooks need no collections (no network in tests)
    pin_dummy_target(ansible, Path(os.environ["AGENTKIT_DUMMY_TARGET_DIR"]))
    for env in vault_index_envs:
        _write(ansible / "group_vars" / env / "vault.index", "# names only\nvault_db_password\n")


def create_admin_project(tmp: Path, backlog: dict[str, str], *, deploy: bool = False) -> Project:
    """Admin repo mode: the code repo (origin.git) holds only code (and the playbooks, with deploy); the
    admin hub (admin.git) holds the profile, domain and backlog, and the project root is the orchestrator's
    checkout of it."""
    vault_password = tmp / "vault-password"
    vault_password.write_text("dummy-vault-password\n", encoding="utf-8")
    raw = profile_dict(vault_password)
    if not deploy:
        del raw["build"], raw["deploy"]
    origin = tmp / "origin.git"
    raw["admin_repo"] = {"code_remote_url": str(origin), "default_branch": "main"}
    profile = Profile.model_validate(raw)

    git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp)
    code_seed = tmp / "code-seed"
    git("init", "-q", "-b", "main", str(code_seed), cwd=tmp)
    _write(code_seed / "app.txt", "base\n")
    _write(code_seed / "CLAUDE.md", "# Conventions\n\nKeep app.txt to one line.\n")
    if deploy:
        _seed_ansible(code_seed, ("staging", "production"))
    git("add", "-A", cwd=code_seed)
    git("commit", "-q", "-m", "initial code", cwd=code_seed, env=identity_env(HUMAN_NAME, HUMAN_EMAIL))
    git("push", "-q", str(origin), "main", cwd=code_seed)

    hub = tmp / "admin.git"
    git("init", "-q", "--bare", "-b", "main", str(hub), cwd=tmp)
    admin_seed = tmp / "admin-seed"
    git("init", "-q", "-b", "main", str(admin_seed), cwd=tmp)
    _write(admin_seed / ".agents" / "profile.yaml", yaml.safe_dump(raw, sort_keys=False))
    _write(admin_seed / ".agents" / "domain.md", DOMAIN)
    _write(admin_seed / ".gitignore", GITIGNORE + ".agents/code/\n")
    for name, text in backlog.items():
        _write(admin_seed / "backlog" / name, text)
    git("add", "-A", cwd=admin_seed)
    git("commit", "-q", "-m", "admin repo", cwd=admin_seed, env=identity_env(HUMAN_NAME, HUMAN_EMAIL))
    git("push", "-q", str(hub), "main", cwd=admin_seed)

    root = tmp / "project"
    git("clone", "-q", str(hub), str(root), cwd=tmp)
    human = tmp / "human"
    git("clone", "-q", str(origin), str(human), cwd=tmp)
    project = Project(tmp=tmp, root=root, origin=origin, human=human, profile=profile, admin_hub=hub)
    project.paths.ensure_runtime_dirs()
    validated, problems = validate_project(project.paths)
    assert validated is not None, problems
    return project

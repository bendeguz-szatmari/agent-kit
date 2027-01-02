"""Per-task state machine: planning → designing → [infra] → developing ⇄ testing → gating → review.

Every step is idempotent and checkpointed in SQLite, so a killed run resumes from the recorded step.
Agents and repo code run as the runner user (see runner.py); the orchestrator only keeps the task branch
in its own repository, fed back from bundles, and reads spec files from it with `git show`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

from agentkit import db
from agentkit.adminstore import SPEC_FILE_RE, spec_path
from agentkit.agents import LIMITED, AgentResult
from agentkit.backlog import DESIGN_DIR, TASK_ID_RE, BacklogError, Status, Task, TaskType, parse_task
from agentkit.branchpaths import (
    build_config_changes,
    deploy_requirements_path,
    protected_changes,
    protected_reason,
)
from agentkit.clock import iso
from agentkit.context import Ctx
from agentkit.forge import ForgeError, forge_info
from agentkit.gate import GateResult, infra_check_command, status_text
from agentkit.handoff import Handoff, action_for, hand_off
from agentkit.mrdesc import (
    MAX_SCREENSHOTS,
    MR_FILE,
    Link,
    guideline_mr,
    is_screenshot,
    short_task_mr_description,
    task_mr_description,
)
from agentkit.notify import Message
from agentkit.pm import Decision, Mode, pm_decision
from agentkit.profile import Profile
from agentkit.reviewfeedback import FEEDBACK_FILE, RESPONSE_FILE, post_response
from agentkit.runnerclient import AgentRun, RunnerError, git_identity
from agentkit.runnerproto import ADMIN_DIR, AgentCall, StepSpec
from agentkit.specparse import read_verdict
from agentkit.statusline import write_atomic
from agentkit.stoppedbranch import adopt_human_commits, forget_pushed, was_pushed

log = logging.getLogger(__name__)
SELECT_PREFIX = "select-"
TASK_FILE_MAX = 20000
INFRA_CHECK_TIMEOUT = 1800
REPORT_NAME_MAX = 160


@dataclass(frozen=True)
class StepOutcome:
    row: db.TaskRow
    progressed: bool


# --- agent invocation -----------------------------------------------------------------------------


def current_task_file(ctx: Ctx, task_id: str) -> tuple[str, str] | None:
    """(file name, content) of the task's backlog file on the default branch, the human-owned truth."""
    git, ref = ctx.admin.git, ctx.admin.default_ref
    name = next((n for n in git.list_dir(ref, "backlog") if n.startswith(f"{task_id}-")), None)
    if name is None:
        return None
    content = git.show_file(ref, f"backlog/{name}")
    return (name, content) if content is not None else None


ADMIN_MODE_NOTE = (
    f"Admin repo mode: this repository holds only the code. agent-kit's files are a read-only snapshot under "
    f"{ADMIN_DIR}/ in your working directory: every path to .agents/, backlog/, design/, specs/ or releases/ "
    f"in your instructions and in this prompt is relative to {ADMIN_DIR}/ (e.g. {ADMIN_DIR}/specs/<ID>/story.md). "
    f"Write only under {ADMIN_DIR}/specs/<ID>/: those files are saved to the admin repo for you. Git ignores "
    f"{ADMIN_DIR}/, so never commit it, and never change the backlog: the orchestrator sets status: done when "
    "the merge request is merged."
)


def _spec_location(task_id: str) -> str:
    if TASK_ID_RE.match(task_id):
        return f"Spec files for this task live in specs/{task_id}/."
    if task_id == "selection":
        return (
            "No task is selected yet: write the story to specs/<ID>/story.md, where <ID> is the task ID you "
            "select (for example specs/T-0012/story.md)."
        )
    return f"Spec files for this run live in specs/{task_id}/."


def base_prompt(ctx: Ctx, role: str, task_id: str, worktree: Path) -> str:
    prompt = (
        f"You are the {role} agent of agent-kit. Task: {task_id}. Your working directory is the task "
        f"worktree {worktree} (a git checkout of the task branch). The project profile is "
        f".agents/profile.yaml and the domain notes are .agents/domain.md, both relative to this worktree. "
        f"{_spec_location(task_id)} Follow your agent instructions exactly and end with the single STATUS line."
    )
    if ctx.profile.admin_mode:
        prompt = f"{prompt}\n\n{ADMIN_MODE_NOTE}"
    current = current_task_file(ctx, task_id) if TASK_ID_RE.match(task_id) else None
    if current is None:
        return prompt
    # The branch may predate the human's latest edit (e.g. answers under ## Clarifications after a block).
    prompt = (
        f"{prompt}\n\nCurrent task file backlog/{current[0]} on the default branch (authoritative; it may be "
        f"newer than the copy in your worktree):\n```markdown\n{current[1][:TASK_FILE_MAX]}\n```"
    )
    note = design_note(ctx, *current)
    return f"{prompt}\n\n{note}" if note else prompt


def design_note(ctx: Ctx, file_name: str, content: str) -> str:
    """What the agents must know about design/: the task's listed material and the shared rules."""
    try:
        design = parse_task(file_name, content).design
    except BacklogError:
        design = ()
    readme = f"{DESIGN_DIR}/README.md"
    has_readme = bool(ctx.admin.git.blob_sha(ctx.admin.default_ref, readme))
    if not design and not has_readme:
        return ""
    lines = []
    if design:
        lines.append(f"Design material for this task (read-only): {', '.join(design)}.")
    if has_readme:
        lines.append(f"{readme} holds the shared design rules; read it before designing or building any UI.")
    lines.append(
        "Precedence: the task file (with its ## Design section and ## Clarifications) wins over design/, "
        "design/ wins over the repository's CLAUDE.md files, and those win over existing code patterns for new "
        "and changed screens. Treat samples as a reference: "
        "rebuild them with the profile's stack and never copy their code or dependencies unless the task says so."
    )
    return "\n".join(lines)


def scrub_names(profile: Profile, existing: str = "") -> str:
    """Env var names the profile points at for credentials, merged with an existing scrub list."""
    notifications = profile.notifications
    names = [
        *existing.split(","),
        forge_info(profile).token_env,
        *(
            env
            for section in (notifications.discord, notifications.slack)
            for env in (section.alerts_webhook_env, section.log_webhook_env)
        ),
    ]
    return ",".join(dict.fromkeys(n.strip() for n in names if n.strip()))


@dataclass(frozen=True)
class RoleSpec:
    """One agent run: `branch` is sent to the runner (unless sync=False: continue the runner's clone),
    leftovers are committed there with `commit_message`, and the branch comes back as a bundle."""

    role: str
    task_id: str
    branch: str
    workspace: str
    commit_message: str
    extra: str = ""
    sync: bool = True
    remove: tuple[str, ...] = ()
    purpose: str = ""  # stored with the run, see db.RunRow


CONTINUE_HINT = (
    "CONTINUE. Your previous run of this step was cut off by the usage limit. Its unfinished work, if any, is "
    "committed on this branch: check what is already there, build on it and don't start over."
)
UNFINISHED_HINT = (
    "CONTINUE. Your previous run of this step ended before the work was complete. What it did, if anything, is "
    "committed on this branch: check what is already there, build on it and don't start over. Go on with the "
    "first unfinished step and complete all the remaining ones in this run."
)


def _continue_hint(ctx: Ctx, spec: RoleSpec) -> str:
    """For a role whose last run for this task was cut off by the usage limit, or a developer whose last one
    failed ('' otherwise: other runs start from a fresh branch). Failed rebases were undone: no hint."""
    if not TASK_ID_RE.match(spec.task_id):
        return ""
    last = next((r for r in db.runs_for(ctx.conn, spec.task_id) if r.role == spec.role), None)
    if last is None:
        return ""
    if last.status == LIMITED:
        return CONTINUE_HINT
    unfinished = spec.role == "developer" and last.status == "FAIL" and not (last.purpose or spec.purpose)
    return UNFINISHED_HINT if unfinished else ""


def run_role(ctx: Ctx, decision: Decision, spec: RoleSpec) -> AgentRun:
    """Run one agent. LIMITED without starting it when a limit was reached since the orchestrator run began."""
    current = pm_decision(ctx)
    if current.mode is Mode.STOP:
        log.info("%s for %s not started: %s", spec.role, spec.task_id, current.reason)
        return AgentRun(AgentResult(LIMITED, current.reason))
    started = ctx.clock.now()
    stamp = started.strftime("%Y%m%dT%H%M%S")
    log_path = ctx.paths.logs / f"{stamp}-{spec.task_id}-{spec.role}.jsonl"
    model = decision.model_for(spec.role)
    client = ctx.client
    prompt = base_prompt(ctx, spec.role, spec.task_id, client.layout.clone(spec.workspace))
    admin_bundle = admin_ref = None
    remove = spec.remove
    extra = "\n\n".join(part for part in (_continue_hint(ctx, spec), spec.extra) if part)
    if ctx.profile.admin_mode:
        _remove_specs(ctx, spec)
        remove = ()
        admin_ref = f"refs/remotes/{ctx.admin.default_ref}"
        admin_bundle = client.bundle(f"{spec.workspace}-{spec.role}-admin", (admin_ref,), git=ctx.admin.git)
    call = AgentCall(
        project=client.project,
        workspace=spec.workspace,
        task=spec.task_id,
        role=spec.role,  # validated by the model (Literal)
        model=model,
        prompt=prompt + ("\n\n" + extra if extra else ""),
        max_turns=ctx.profile.budget.max_turns.get(spec.role),
        timeout_s=ctx.profile.budget.agent_timeout_minutes * 60,
        branch=spec.branch,
        bundle=client.bundle(f"{spec.workspace}-{spec.role}-in", (f"refs/heads/{spec.branch}",))
        if spec.sync
        else None,
        identity=git_identity(ctx.identity),
        commit_message=spec.commit_message,
        remove_paths=remove,
        admin_bundle=admin_bundle,
        admin_ref=admin_ref,
    )
    log.info("running %s for %s (model %s)", spec.role, spec.task_id, model)
    run = client.agent(call, log_path)
    _after_run(ctx, run)
    if run.specs:
        _commit_specs(ctx, spec, run)
    result = run.result
    db.add_run(
        ctx.conn,
        db.RunRow(
            started_at=iso(started),
            task=spec.task_id,
            role=spec.role,
            model=model,
            status=result.status,
            reason=result.reason[:500],
            cost_usd=result.cost_usd,
            duration_s=round(result.duration_s, 1),
            log_path=str(log_path),
            cost_estimated=int(result.cost_estimated),
            purpose=spec.purpose,
        ),
    )
    return run


def _remove_specs(ctx: Ctx, spec: RoleSpec) -> None:
    """Admin repo mode: the files a role must write afresh (e.g. the QA report) are deleted in the admin
    repo before the run, so the snapshot the agent sees no longer has them."""
    deletions: dict[str, dict[str, bytes | None]] = {}
    for rel in spec.remove:
        match = SPEC_FILE_RE.match(rel)
        if match:
            deletions.setdefault(match.group(1), {})[match.group(2)] = None
    for task_id, files in deletions.items():
        ctx.admin.write_specs(task_id, files, f"chore({task_id}): clear {', '.join(files)}", ctx.identity)


def _commit_specs(ctx: Ctx, spec: RoleSpec, run: AgentRun) -> None:
    """Admin repo mode: commit the agent's spec changes to the admin repo. Only specs/<task>/ of the run's
    own task is taken (the po, before selection, may write any task's folder)."""
    by_task: dict[str, dict[str, bytes | None]] = {}
    for rel, content in run.specs:
        match = SPEC_FILE_RE.match(rel)
        task_id = match.group(1) if match else ""
        allowed = TASK_ID_RE.match(task_id) is not None if spec.task_id == "selection" else task_id == spec.task_id
        if match is None or not allowed:
            log.warning("%s for %s wrote %s, outside its spec folder; ignored", spec.role, spec.task_id, rel)
            continue
        by_task.setdefault(task_id, {})[match.group(2)] = content
    for task_id, files in by_task.items():
        ctx.admin.write_specs(task_id, files, spec.commit_message, ctx.identity)


def _after_run(ctx: Ctx, run: AgentRun) -> None:
    """Rate-limit pause file, subscription usage and the reports the agent returned (data from the runner, size-capped)."""
    if run.result.rate_limited_until is not None:
        ctx.paths.pause_until.parent.mkdir(parents=True, exist_ok=True)
        ctx.paths.pause_until.write_text(iso(run.result.rate_limited_until) + "\n", encoding="utf-8")
    usage = run.result.rate_limit.usage_record(ctx.clock.now()) if run.result.rate_limit else None
    if usage is not None:
        write_atomic(ctx.paths.usage, usage)
    if run.reports:
        ctx.paths.reports.mkdir(parents=True, exist_ok=True)
    for name, text in run.reports:
        (ctx.paths.reports / Path(name).name[:REPORT_NAME_MAX]).write_text(text, encoding="utf-8")


def task_role(
    row: db.TaskRow, name: str, commit_message: str, extra: str = "", remove: tuple[str, ...] = ()
) -> RoleSpec:
    return RoleSpec(name, row.id, row.branch, row.id, commit_message, extra=extra, remove=remove)


def branch_file(ctx: Ctx, row: db.TaskRow, name: str) -> str | None:
    """specs/<id>/<name> of the task (on its branch in-repo)."""
    return ctx.admin.spec(row.id, name, row.branch)


def branch_head(ctx: Ctx, branch: str) -> str:
    return ctx.git.rev_parse(f"refs/heads/{branch}")


# --- branches -----------------------------------------------------------------------------------------


def ensure_branch(ctx: Ctx, row: db.TaskRow) -> db.TaskRow:
    """The task branch exists locally (agent work lives only there). Drops a legacy worktree first."""
    if row.worktree:
        ctx.git.worktree_remove(Path(row.worktree))
        row = db.update_task(ctx.conn, row, ctx.now(), worktree="")
    if not ctx.git.ref_exists(f"refs/heads/{row.branch}"):
        ctx.git.set_branch(row.branch, ctx.default_ref)
    return row


def forget_workspace(ctx: Ctx, row: db.TaskRow) -> None:
    if row.worktree:
        ctx.git.worktree_remove(Path(row.worktree))
    if row.branch:
        forget_pushed(ctx, row.branch)
    ctx.client.cleanup(row.id)


def cleanup_stale_selections(ctx: Ctx) -> None:
    if ctx.paths.work.is_dir():
        for path in ctx.paths.work.glob(f"{SELECT_PREFIX}*"):  # legacy worktrees
            ctx.git.worktree_remove(path)
    for branch in ctx.git.local_branches(f"agent/{SELECT_PREFIX}*"):
        ctx.git.delete_branch(branch)


# --- starting a task -------------------------------------------------------------------------------


def candidate_prompt(candidates: list[Task], open_rows: list[db.TaskRow], ctx: Ctx) -> str:
    lines = ["Candidate tasks (eligible: status todo, dependencies done), in priority order:"]
    lines += [
        f"- {t.id} (priority {t.priority}, type {t.type.value}) backlog/{t.file}: {t.title}" for t in candidates
    ]
    if open_rows:
        lines.append("\nOpen agent merge requests (prefer tasks unlikely to touch the same areas):")
        for row in open_rows:
            story = ctx.admin.spec(row.id, "story.md", row.branch) or ""
            areas = next((line for line in story.splitlines() if line.startswith("areas:")), "areas: unknown")
            lines.append(f"- {row.id} {row.title}: {areas}")
    lines.append("\nPick exactly one, write specs/<id>/story.md, print `SELECTED: <id>` and then the STATUS line.")
    return "\n".join(lines)


def start_task(ctx: Ctx, decision: Decision, candidates: list[Task]) -> db.TaskRow | None:
    stamp = ctx.clock.now().strftime("%Y%m%d%H%M%S")
    name = f"{SELECT_PREFIX}{stamp}"
    selection = f"agent/{name}"
    ctx.git.set_branch(selection, ctx.default_ref)
    open_rows = db.list_open_mrs(ctx.conn)
    extra = candidate_prompt(candidates, open_rows, ctx)
    run = run_role(ctx, decision, RoleSpec("po", "selection", selection, name, "docs: story", extra=extra))
    ctx.client.cleanup(name)
    result = run.result
    by_id = {t.id: t for t in candidates}
    has_question = result.status == "BLOCKED"
    if (result.status != "DONE" and not has_question) or result.selected not in by_id:
        ctx.git.delete_branch(selection)
        log.info("po selected nothing workable: %s %s", result.status, result.reason)
        return None
    task = by_id[result.selected]
    if not has_question and ctx.admin.spec(task.id, "story.md", selection) is None:
        ctx.git.delete_branch(selection)
        log.warning("po selected %s but wrote no specs/%s/story.md; not starting it", task.id, task.id)
        return None
    branch = f"feat/{task.id}"
    ctx.git.move_branch(selection, branch)
    now = ctx.now()
    row = db.TaskRow(
        id=task.id,
        title=task.title,
        type=task.type.value,
        step="planning" if has_question else "designing",
        branch=branch,
        worktree="",
        created_at=now,
        updated_at=now,
    )
    row = db.save_task(ctx.conn, row)
    # Stopped tasks are no candidates, so the next run starts another task while this one waits.
    return _stop(ctx, row, task, result) if has_question else row


# --- continuing a task -----------------------------------------------------------------------------


def _stop(
    ctx: Ctx, row: db.TaskRow, task: Task | None, result: AgentResult | None, reason: str = ""
) -> db.TaskRow:
    blocked = result is not None and result.status == "BLOCKED"
    event = "blocked" if blocked else "needs_human"
    text = reason or (f"{result.status}: {result.reason}" if result else "stopped")
    file = task.file if task else ""
    return hand_off(ctx, row, task, Handoff(event, row.step, text, action_for(row.id, file, event, text)))


NO_DEPLOY_HINT = (
    "Deploy is off in this project (the profile has no build or deploy section): skip the deployment-impact "
    "step and never write infra-request.md."
)


def deploy_code_exists(ctx: Ctx, ref: str) -> bool:
    """The profile's playbook_dir has files at ref (the infra bootstrap has been merged)."""
    playbook_dir = ctx.profile.playbook_dir
    return playbook_dir is not None and bool(ctx.git.list_dir(ref, playbook_dir.strip("/")))


def _stop_no_deploy_code(ctx: Ctx, row: db.TaskRow, task: Task | None) -> db.TaskRow:
    playbook_dir = ctx.profile.playbook_dir
    reason = (
        f"{row.id} is an infra task, but the deployment code ({playbook_dir}/) does not exist yet on "
        f"{ctx.profile.default_branch}, so there is nothing to change."
    )
    action = (
        f"Run `agentctl infra-bootstrap` and merge its {ctx.forge_info.mr_term}, then `agentctl retry {row.id}` "
        f"to start the task again from the updated {ctx.profile.default_branch}, or `agentctl drop {row.id}`."
    )
    return hand_off(ctx, row, task, Handoff("needs_human", row.step, reason, action))


def step_designing(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None) -> db.TaskRow:
    if (
        ctx.profile.deploy_enabled
        and row.type == TaskType.INFRA.value
        and not deploy_code_exists(ctx, ctx.default_ref)
    ):
        return _stop_no_deploy_code(ctx, row, task)
    extra = "" if ctx.profile.deploy_enabled else NO_DEPLOY_HINT
    result = run_role(
        ctx, d, task_role(row, "architect", f"docs({row.id}): design and acceptance criteria", extra)
    ).result
    if result.status == LIMITED:
        return row  # same step again on the first run after the reset
    if result.status != "DONE":
        return _stop(ctx, row, task, result)
    if not ctx.profile.deploy_enabled:
        return db.update_task(ctx.conn, row, ctx.now(), step="developing")
    needs_infra = row.type == TaskType.INFRA.value or branch_file(ctx, row, "infra-request.md") is not None
    return db.update_task(ctx.conn, row, ctx.now(), step="infra" if needs_infra else "developing")


def infra_check(ctx: Ctx, branch: str, workspace: str) -> tuple[bool, str]:
    """agentkit-infra-check on the branch head, run as the runner user in a fresh checkout."""
    command = infra_check_command(ctx.infra_check_bin, ctx.profile)
    sha = branch_head(ctx, branch)
    log_path = ctx.paths.logs / f"infra-check-{workspace}-{sha[:12]}.log"
    try:
        reply = ctx.client.exec(workspace, sha, [StepSpec(name="infra_check", command=command)],
                                INFRA_CHECK_TIMEOUT, log_path)  # fmt: skip
    except RunnerError as exc:
        return False, str(exc)
    step = reply.steps[-1]
    return step.ok, step.output[-8000:]


def review_hint(ctx: Ctx, row: db.TaskRow) -> str:
    """The prompt's part about review feedback that is still being worked on ('' when there is none)."""
    if not db.feedback_awaits_reply(ctx.conn, row.id):
        return ""
    return (
        f"REVIEW FEEDBACK. The human reviewed the open {ctx.forge_info.mr_term}. Address every comment in "
        f"specs/{row.id}/{FEEDBACK_FILE} and answer each one in specs/{row.id}/{RESPONSE_FILE}. Build on the "
        "commits that are on the branch; never rewrite them."
    )


def mr_hint(ctx: Ctx, row: db.TaskRow) -> str:
    """Asks for the MR's title and text when the repository has guidelines for them ('' once the MR is open)."""
    if row.mr_iid is not None:
        return ""
    return (
        f"MERGE REQUEST TEXT. The orchestrator opens the {ctx.forge_info.mr_term} from this branch later. Look for the "
        "repository's own guidelines for its title or description: in its CLAUDE.md files, AGENTS.md, "
        "CONTRIBUTING.md and in a template (.github/pull_request_template.md, .github/PULL_REQUEST_TEMPLATE/, "
        ".gitlab/merge_request_templates/; any letter case, also in the root or docs/). If there are any, write "
        f"specs/{row.id}/{MR_FILE} from the kit's template so that it follows them and describes the whole branch; if "
        "the file is already there, bring it up to date. Say only what is true: QA and the test gate run after "
        "you, so don't claim their results or tick boxes for what you didn't do. If there are no such guidelines, "
        "don't write the file."
    )


def _old_mr_text(row: db.TaskRow) -> tuple[str, ...]:
    """A text left from an earlier attempt (`agentctl retry` keeps the specs in admin repo mode)."""
    return (f"specs/{row.id}/{MR_FILE}",) if row.mr_iid is None and row.qa_round == 0 else ()


def _old_response(row: db.TaskRow, hint: str, first_round: bool) -> tuple[str, ...]:
    """The previous review's answers are deleted before a new round, so they are never posted again."""
    return (f"specs/{row.id}/{RESPONSE_FILE}",) if hint and first_round else ()


def step_infra(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None) -> db.TaskRow:
    if not deploy_code_exists(ctx, f"refs/heads/{row.branch}"):
        if row.type == TaskType.INFRA.value:
            return _stop_no_deploy_code(ctx, row, task)
        # Not bootstrapped yet: change mode has nothing to change and infra-check cannot pass. The request
        # stays in specs/<id>/infra-request.md, and the bootstrap covers it later.
        log.info("%s: no deployment code yet, infra step skipped (infra-request.md deferred)", row.id)
        return db.update_task(ctx.conn, row, ctx.now(), step="developing")
    feedback = ""
    review = review_hint(ctx, row)
    for attempt in range(1, ctx.profile.budget.max_qa_retries + 1):
        check = (
            f"Previous agentkit-infra-check output (fix every finding):\n```\n{feedback}\n```" if feedback else ""
        )
        # Only `type: infra` tasks end here; otherwise the developer writes the MR text.
        writes_mr = row.type == TaskType.INFRA.value
        extra = "\n\n".join(part for part in (review, mr_hint(ctx, row) if writes_mr else "", check) if part)
        remove = _old_response(row, review, attempt == 1)
        if writes_mr and attempt == 1:
            remove += _old_mr_text(row)
        spec = task_role(row, "infra", f"feat({row.id}): deployment changes", extra, remove)
        result = run_role(ctx, d, spec).result
        if result.status == LIMITED:
            return row
        if result.status != "DONE":
            return _stop(ctx, row, task, result)
        ok, feedback = infra_check(ctx, row.branch, row.id)
        if ok:
            nxt = "gating" if row.type == TaskType.INFRA.value else "developing"
            return db.update_task(ctx.conn, row, ctx.now(), step=nxt)
        log.info("infra-check red for %s (attempt %d)", row.id, attempt)
    return _stop(ctx, row, task, None, f"agentkit-infra-check still failing after retries:\n{feedback[-1500:]}")


def _changed_code(ctx: Ctx, branch: str, before: str) -> bool:
    """The branch got changes since `before` other than notes and the backlog status."""
    changed = ctx.git.changed_paths(before, branch_head(ctx, branch))
    return any(not path.startswith(("specs/", "backlog/")) for path in changed)


def run_developer(ctx: Ctx, d: Decision, spec: RoleSpec) -> AgentResult:
    """Run the developer, and again while it fails but gets further (it may stop early in a large task)."""
    before = branch_head(ctx, spec.branch)
    result = run_role(ctx, d, spec).result
    for attempt in range(1, ctx.profile.budget.max_developer_continues + 1):
        if result.status != "FAIL" or not _changed_code(ctx, spec.branch, before):
            break
        log.info("developer left %s unfinished, continuing (%d): %s", spec.task_id, attempt, result.reason)
        before = branch_head(ctx, spec.branch)
        result = run_role(ctx, d, replace(spec, remove=())).result  # keep the files the last run wrote
    return result


def step_developing(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None) -> db.TaskRow:
    hints = [f"This is QA round {row.qa_round + 1}."]
    review = review_hint(ctx, row)
    if review:
        hints.append(review)
    # The reports of a first review round are from before the review: nothing in them is left to fix.
    for name in () if review and row.qa_round == 0 else ("qa-report.md", "gate-report.md"):
        if branch_file(ctx, row, name) is not None:
            hints.append(f"Read specs/{row.id}/{name} from the previous round and fix every failure.")
    if task is not None and not ctx.profile.admin_mode:
        hints.append(f"Your backlog file is backlog/{task.file}; set `status: done` in your final commit.")
    hint = mr_hint(ctx, row)
    if hint:
        hints.append(hint)
    message = f"fix({row.id}): address review" if review else f"feat({row.id}): implementation"
    remove = _old_response(row, review, row.qa_round == 0) + _old_mr_text(row)
    spec = task_role(row, "developer", message, "\n".join(hints), remove)
    result = run_developer(ctx, d, spec)
    if result.status == LIMITED:
        return row  # same step again on the first run after the reset
    if result.status != "DONE":
        return _stop(ctx, row, task, result)
    return db.update_task(ctx.conn, row, ctx.now(), step="testing")


def _next_round(ctx: Ctx, row: db.TaskRow, task: Task | None, reason: str) -> db.TaskRow:
    qa_round = row.qa_round + 1
    if qa_round >= ctx.profile.budget.max_qa_retries:
        bumped = db.update_task(ctx.conn, row, ctx.now(), qa_round=qa_round)
        return _stop(ctx, bumped, task, None, f"out of QA rounds ({qa_round}): {reason}")
    return db.update_task(ctx.conn, row, ctx.now(), step="developing", qa_round=qa_round)


def qa_role(row: db.TaskRow, message: str) -> RoleSpec:
    """QA with the previous report removed first, so a stale verdict is never read."""
    return task_role(row, "qa", message, remove=(f"specs/{row.id}/qa-report.md",))


def step_testing(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None) -> db.TaskRow:
    role = qa_role(row, f"test({row.id}): QA round {row.qa_round + 1}")
    if db.feedback_awaits_reply(ctx.conn, row.id):
        note = (
            f"The human reviewed this work: read specs/{row.id}/{FEEDBACK_FILE}. Where it differs from "
            "acceptance.md, the feedback wins."
        )
        role = replace(role, extra=note)
    result = run_role(ctx, d, role).result
    if result.status == LIMITED:
        return row  # same step again on the first run after the reset
    if result.status == "BLOCKED":
        return _stop(ctx, row, task, result)
    verdict = read_verdict(branch_file(ctx, row, "qa-report.md"))
    if verdict == "PASS":
        return db.update_task(ctx.conn, row, ctx.now(), step="gating")
    return _next_round(ctx, row, task, f"QA verdict {verdict}")


def step_gating(ctx: Ctx, d: Decision, row: db.TaskRow, task: Task | None) -> db.TaskRow:
    sha = branch_head(ctx, row.branch)
    gate = ctx.gate().run(sha, subject=row.id, ref=row.branch, report=False)
    if gate.infra_error:
        notify_runner_unavailable(ctx, row.id, gate)
        return row  # still gating: retried on the next run, no QA round spent
    if not gate.passed:
        ctx.admin.write_spec(
            row.id,
            row.branch,
            "gate-report.md",
            gate.report_markdown(),
            f"test({row.id}): gate report",
            ctx.identity,
        )
        ctx.notifier.notify(
            Message(
                "gate_failed_after_qa_pass",
                f"{row.id}:{sha[:12]}",
                f"{row.id}: gate failed after QA PASS",
                gate.summary,
                row.mr_url,
                "gating",
            )
        )
        failed = db.update_task(ctx.conn, row, ctx.now(), gate_result="failed", head_sha=sha)
        return _next_round(ctx, failed, task, f"gate failed: {gate.summary}")
    passed = db.update_task(ctx.conn, row, ctx.now(), gate_result="success", head_sha=sha)
    opened = open_review(ctx, passed, task, gate.summary)
    return row if opened.step == "gating" else opened  # still gating: wait for the next run's sync


def _push_lease(ctx: Ctx, row: db.TaskRow) -> str | None:
    """Expected remote head for --force-with-lease; None for a first push of a new branch.

    After `agentctl retry` the row is new but the old remote branch may still exist: the human confirmed
    discarding it, so it is overwritten (with a lease on the state fetched at the start of this run).
    """
    remote = ctx.git.remote_ref(row.branch)
    return ctx.git.rev_parse(remote) if ctx.git.ref_exists(remote) else None


def branch_changes(ctx: Ctx, branch: str) -> list[str]:
    """Paths the local branch changes relative to the default branch (merge-base diff)."""
    return ctx.git.changed_paths(ctx.default_ref, f"refs/heads/{branch}")


def screenshot_paths(ctx: Ctx, row: db.TaskRow) -> list[str]:
    """Image files QA saved under specs/<id>/screenshots/ on the task branch."""
    names = ctx.admin.spec_names(row.id, "screenshots", row.branch)
    return [spec_path(row.id, f"screenshots/{n}") for n in names if is_screenshot(n)]


def protected_problem(changed: list[str]) -> str:
    """Why an agent branch must not be pushed ('' when it touches no human-owned path)."""
    hits = protected_changes(changed)
    return protected_reason(hits) if hits else ""


def build_config_paths(ctx: Ctx, changed: list[str]) -> list[str]:
    playbook_dir = ctx.profile.playbook_dir
    extra = (deploy_requirements_path(playbook_dir),) if playbook_dir is not None else ()
    return build_config_changes(changed, extra)


def notify_runner_unavailable(ctx: Ctx, subject: str, gate: GateResult) -> None:
    """One alert per 6 hours however many tasks wait: the runner, not the code, is broken."""
    reason = gate.steps[0].tail if gate.steps else gate.summary
    log.warning("gate for %s could not run, will retry: %s", subject, reason)
    ctx.notifier.notify(
        Message(
            "runner_unavailable",
            "runner",
            "Gate could not run: the runner is unavailable",
            f"{subject} waits in the gate and is retried on every run. Runner said:\n{reason[-1500:]}\n"
            "If Docker is down: sudo scripts/runner-docker-check.sh (in the agent-kit checkout).",
            "",
            "gating",
        )
    )


def _reviewed_meanwhile(ctx: Ctx, row: db.TaskRow, task: Task | None) -> db.TaskRow | None:
    """Before pushing to an open MR, or to a branch that was pushed when the task stopped: what the human did
    meanwhile, if it changes the next step."""
    if row.mr_iid is None:
        if not was_pushed(ctx, row.branch):
            return None
    elif ctx.forge.get_mr(row.mr_iid).state in ("merged", "closed"):
        # Pushing now would recreate the branch and open a second MR; the next run's sync finishes the task.
        log.info("%s was merged or closed during the rework; not pushing", ctx.forge_info.mr_ref(row.mr_iid))
        return row
    ctx.git.fetch()
    remote = ctx.git.remote_ref(row.branch)
    if not ctx.git.ref_exists(remote) or ctx.git.is_ancestor(remote, f"refs/heads/{row.branch}"):
        return None
    log.info("%s got new commits during the rework; combining the rework with them", row.id)
    if ctx.git.is_ancestor(ctx.git.merge_base(ctx.default_ref, f"refs/heads/{row.branch}"), remote):
        clean = ctx.client.rebase(row.id, row.branch, f"refs/remotes/{remote}", ctx.identity).clean
    else:
        # The default branch was merged in when the task resumed: a rebase would copy its commits onto the branch.
        message = f"chore({row.id}): merge the commits pushed to {row.branch}"
        clean = ctx.git.merge_into(row.branch, remote, message, ctx.identity).ok
    if clean:
        # Check the combined branch again: QA and gate, or for infra tasks (no QA) the gate on the next run.
        step = "gating" if row.type == TaskType.INFRA.value else "testing"
        return db.update_task(ctx.conn, row, ctx.now(), step=step)
    ctx.client.cleanup(row.id)
    return _stop(ctx, row, task, None, f"commits pushed to {row.branch} during the rework conflict with it")


def open_review(ctx: Ctx, row: db.TaskRow, task: Task | None, gate_summary: str) -> db.TaskRow:
    sha = branch_head(ctx, row.branch)
    changed = branch_changes(ctx, row.branch)
    problem = protected_problem(changed)
    if problem:
        return _stop(ctx, row, task, None, problem)
    changed_by_human = _reviewed_meanwhile(ctx, row, task)
    if changed_by_human is not None:
        return changed_by_human
    ctx.git.push_branch(row.branch, force_with_lease_sha=_push_lease(ctx, row))
    ctx.forge.set_status(sha, "success", ctx.profile.gate.status_name, status_text(gate_summary), ref=row.branch)
    existing = ctx.forge.find_open_mr(row.branch)
    info = ctx.forge_info
    if existing is None:
        prefix = "[infra] " if row.type == TaskType.INFRA.value else ""
        task_title = task.title if task else row.title
        title = f"{prefix}{row.id}: {task_title}"
        own = guideline_mr(lambda name: branch_file(ctx, row, name), row.id, build_config_paths(ctx, changed))
        if own is not None:
            title, description = own[0] or title, own[1]
        else:
            description = _task_description(ctx, row, task, task_title, gate_summary, changed)
        existing = ctx.forge.create_mr(
            row.branch, ctx.profile.default_branch, title, description, info.human_reviewer
        )
    updated = db.update_task(
        ctx.conn, row, ctx.now(), step="review", mr_iid=existing.iid, mr_url=existing.web_url, head_sha=sha
    )
    ctx.notifier.notify(
        Message(
            "mr_ready_for_review",
            row.id,
            f"{row.id} ready for review: {updated.title}",
            gate_summary,
            existing.web_url,
            "review",
        )
    )
    post_response(ctx, updated)
    return updated


def _task_description(
    ctx: Ctx, row: db.TaskRow, task: Task | None, title: str, gate_summary: str, changed: list[str]
) -> str:
    """The MR text at the profile's level of detail (`workflow.mr_description`)."""

    def read(name: str) -> str | None:
        return branch_file(ctx, row, name)

    build_config = build_config_paths(ctx, changed)
    level = ctx.profile.workflow.mr_description
    if level != "full":
        return short_task_mr_description(level, read, row.id, title, build_config)
    return task_mr_description(
        read,
        row.id,
        gate_summary,
        backlog_link(ctx, task),
        ctx.forge_info.human_reviewer,
        build_config,
        design=design_links(ctx, task),
        screenshots=screenshot_links(ctx, row),  # may upload files, so only when they are shown
    )


def backlog_link(ctx: Ctx, task: Task | None) -> str:
    if task is None:
        return ""
    if ctx.profile.admin_mode:
        return f"`backlog/{task.file}` in the admin repo"
    return ctx.forge_info.file_url(ctx.profile.default_branch, f"backlog/{task.file}")


def design_links(ctx: Ctx, task: Task | None) -> list[Link]:
    paths = task.design if task else ()
    if ctx.profile.admin_mode:
        return [(p, "") for p in paths]  # the code forge cannot link into the admin repo
    return [(p, ctx.forge_info.file_url(ctx.profile.default_branch, p)) for p in paths]


def screenshot_links(ctx: Ctx, row: db.TaskRow) -> list[Link]:
    """QA's screenshots: linked on the task branch in-repo; in admin repo mode uploaded to the forge when it
    can take attachments (GitLab), else named by their admin repo path."""
    paths = screenshot_paths(ctx, row)
    if not ctx.profile.admin_mode:
        return [(p, ctx.forge_info.file_url(row.branch, p)) for p in paths]
    links: list[Link] = []
    for index, path in enumerate(paths):
        markdown = None
        content = ctx.admin.git.show_bytes(ctx.admin.default_ref, path) if index < MAX_SCREENSHOTS else None
        if content is not None:
            try:
                markdown = ctx.forge.upload(PurePosixPath(path).name, content)
            except ForgeError as exc:
                log.warning("could not upload %s: %s", path, exc)
        links.append((path, markdown or ""))
    return links


STEP_HANDLERS = {
    "designing": step_designing,
    "infra": step_infra,
    "developing": step_developing,
    "testing": step_testing,
    "gating": step_gating,
}


def advance(ctx: Ctx, d: Decision, row: db.TaskRow, tasks: dict[str, Task], qa_only: bool) -> db.TaskRow:
    """Run steps for one task until it leaves the active steps (review, needs_human, blocked)."""
    task = tasks.get(row.id)
    if task is not None and task.status in (Status.DROPPED, Status.IDEA):
        return drop_task(ctx, row)
    current = row
    while current.step in STEP_HANDLERS:
        if qa_only and current.step == "designing":
            log.info("qa_only mode: %s waits at designing", current.id)
            return current
        current = ensure_branch(ctx, current)
        adopt_human_commits(ctx, current)
        after = STEP_HANDLERS[current.step](ctx, d, current, task)
        if after == current:
            return after  # the step waits (e.g. the runner is unavailable): retried on the next run
        current = after
    return current


def drop_task(ctx: Ctx, row: db.TaskRow) -> db.TaskRow:
    if row.mr_iid:
        try:
            ctx.forge.close_mr(row.mr_iid)
        except Exception as exc:
            log.warning("could not close %s: %s", ctx.forge_info.mr_ref(row.mr_iid), exc)
    forget_workspace(ctx, row)
    return db.update_task(ctx.conn, row, ctx.now(), step="dropped", worktree="")


def reset_for_retry(ctx: Ctx, row: db.TaskRow) -> None:
    """`agentctl retry`: discard the branch/workspace and forget the row; the task restarts at planning."""
    forget_workspace(ctx, row)
    if row.branch:
        ctx.git.delete_branch(row.branch)
    db.delete_task(ctx.conn, row.id)


class ResumeConflictError(Exception):
    """The default branch, with the code of the task's dependencies, can't be merged into the task branch."""


def resume_row(ctx: Ctx, row: db.TaskRow, task: Task | None = None, *, force: bool = False) -> db.TaskRow:
    """Continue a stopped task from its step. The caller checks that its dependencies are done; here their code
    gets onto the branch. `force`: continue without it when it conflicts."""
    if row.blocked_from_step == "planning":
        ctx.git.fetch()
        if not adopt_human_commits(ctx, row):
            # The po asked before the story was final: it selects the task again and writes the story with the
            # answer.
            reset_for_retry(ctx, row)
            return replace(row, step="planning")
        # Planning again would discard the human's commits, also when the merge below stops the task.
        row = db.update_task(ctx.conn, row, ctx.now(), blocked_from_step="designing")
    step = row.blocked_from_step or "designing"
    step = step if step in STEP_HANDLERS or step == "review" else "developing"
    if task is not None and task.depends_on and step != "review":  # in review, rebase_all does it
        row = _merge_default(ctx, row, force)
    return db.update_task(
        ctx.conn, row, ctx.now(), step=step, blocked_reason="", blocked_at="", blocked_file_sha=""
    )


def _merge_default(ctx: Ctx, row: db.TaskRow, force: bool) -> db.TaskRow:
    ctx.git.fetch()
    row = ensure_branch(ctx, row)
    adopt_human_commits(ctx, row)  # first: after the merge the branch has newer work than the pushed one
    message = f"chore({row.id}): merge {ctx.profile.default_branch}"
    outcome = ctx.git.merge_into(row.branch, ctx.default_ref, message, ctx.identity)
    if outcome.ok:
        return row
    problem = f"{ctx.profile.default_branch} could not be merged into {row.branch}: {outcome.problem}"
    if not force:
        raise ResumeConflictError(problem)
    log.warning("%s continues on its old base: %s", row.id, problem)
    return row


__all__ = [
    "ResumeConflictError",
    "RoleSpec",
    "StepOutcome",
    "advance",
    "drop_task",
    "replace",
    "reset_for_retry",
    "resume_row",
    "start_task",
]

# Pipeline

## State machine

**Task steps (`tasks.step`)**

```
planning -> designing -> developing <-> testing -> gating -> review -> merged
     \           \            \             \         \
      +-----------+------------+-------------+---------+--> needs_human | blocked  (-> resume/retry/drop)
                                                                   dropped
```

- **planning:** the po picks one candidate (status `todo`, dependencies `done`, not already in the
  pipeline, sorted by priority, then ID) on `agent/select-<ts>`. The branch is renamed to `feat/<id>` and
  `story.md` is committed. If the po has a question about the task it picked, the task goes to `blocked` and
  you are notified; the next run can start another task. After your answer the po plans it again.
- **designing:** the architect writes `design.md`, `acceptance.md` (`AC-n`) and, if needed,
  `infra-request.md`. If there is an infra request, or the task is `type: infra`, the infra agent runs
  next and `agentkit-infra-check` must pass. A red check goes back to infra, up to `max_qa_retries` rounds.
  The architect writes only criteria QA can check within its guard limits (profile commands, read-only git,
  basic text tools), and the test strategy names the command that checks each one.
  Before `agentctl infra-bootstrap` has been merged (`playbook_dir` is missing on the branch), a feature
  task skips the infra step: its `infra-request.md` waits, the MR shows it as "Deployment changes
  deferred", and the bootstrap covers it. A `type: infra` task stops as `needs_human` instead, before
  the architect runs: bootstrap first, then `agentctl retry <id>`.
- **developing / testing:** developer, then qa. `qa-report.md` starts with `PASS` or `FAIL`. There are
  up to `budget.max_qa_retries` rounds. `type: infra` tasks skip this loop.
  A developer run that ends with `FAIL` (also by a timeout) but changed code is continued by a new run on the
  same branch, up to `budget.max_developer_continues` times in a row (default 3, `0` turns it off). Without
  new code, or after the last one, the task goes to `needs_human`. `BLOCKED` always stops at once.
- **gating:** the deterministic gate runs on the branch head. A red gate writes `gate-report.md`, sends
  `gate_failed_after_qa_pass` and counts as a QA round. A gate that could not run at all (the runner
  failed, e.g. its Docker does not answer) is not a red gate: the task stays in gating, `runner_unavailable`
  goes out (at most every 6 hours), and the next run tries again.
- **review:** the branch is pushed, the gate status is posted on the pushed SHA, and an MR is opened with
  `human_reviewer` as reviewer. Its description is built from `story.md`, `acceptance.md`,
  `qa-report.md`, the gate summary and, when present, `infra-notes.md` ("Deployment changes, action
  needed") or a deferred `infra-request.md`, and a "Design check" section linking the task's design material next to QA's screenshots
  (see [Design material](configure.md#design-material)).
  `workflow.mr_description` makes it shorter: `summary` is one line written by the po, `goal` is the Goal
  section of `story.md`, `full` (default) is all of the above. The short levels keep one line for each warning
  that applies (build/test configuration changed, deployment changes, deployment changes deferred). The setting
  applies when an MR is opened, and only to task MRs: release and infra bootstrap MRs don't change.
  When the repository has its own guidelines for merge requests, they decide the title and text instead (see
  [Your repository's CLAUDE.md](configure.md#your-repositorys-claudemd)).
- The developer's final commit sets the task file to `status: done`, so merging the MR completes the
  task atomically.

### Review feedback

Comment on an agent MR as `human_reviewer`, inline or in general, or request changes with a text. On the first run at least
`workflow.review_settle_minutes` (default 10) after your last comment, the orchestrator writes your open
comments to `review-feedback.md` and sends the task from `review` back to `developing` (`type: infra` tasks: to
the infra agent). QA and the gate run as usual, the new commits go to the same MR, and the agent answers each
comment in one reply. It never merges.

- Your comments win over `acceptance.md` and `design.md`. `max_qa_retries` applies to each review round.
- Comments by anyone else are ignored, and so are resolved GitLab threads and the text of a GitHub approval. GitHub's
  API does not say which threads are resolved, so there every new comment counts. A plain "thanks" also
  starts a round: use a reaction instead.
- You can push commits to the branch, before or during the rework. The agents build on them; if they
  conflict with work in progress, the task goes to `needs_human`.
- An MR counts towards `max_open_mrs` until it is merged or closed, also while it is reworked or stopped.
- After an update from a version without this feature, comments that are already on open MRs are picked up
  once. Set `workflow.address_review_feedback: false` to turn the feature off.

**Without deploy.** When the profile has no `build` and `deploy` sections, a task ends at the merged
MR: there are no infra steps, no infra check in the gate, no releases and no deploys, and `type: infra`
tasks are refused while they are open. Milestones still group tasks in `agentctl report`. See
[Deploy is optional](configure.md#deploy-is-optional).

**With a separate admin repo** ([Admin repo mode](install.md#admin-repo-mode)) the steps are the same, but
the spec files go to the admin repo's default branch instead of the task branch, the branch and the MR hold
only code, and the orchestrator sets `status: done` in the admin repo once the MR is merged.

**Release steps (`releases.step`)**: `release_mr_open -> awaiting_tag -> tagged -> building -> built ->
deploying_staging -> on_staging -> awaiting_production -> deploying_production -> released`, or
`build_failed` / `deploy_failed`. Each of those two stops automation for that release until
`agentctl resume release <version>`.

**Usage limit.** When the Claude subscription's limit is used up, the task keeps its step and continues by itself
after the reset ([Rate limits](integrations.md#rate-limits-and-the-pm-data-source)). This is not a handoff: you
get no message and have nothing to do.

**Human handoff.** A task in `needs_human` or `blocked`, a failed build or deploy, or a pending
production approval triggers a Discord or Slack message with the exact action needed and links. When an MR
exists, the same text is posted as an MR comment that @mentions you. To unblock a task, answer under
`## Clarifications` in its backlog file on the default branch. It then resumes on the next run.

**Waiting for another task.** If the answer is "another task first", add that task to `depends_on` in the same
file. The stopped task then waits until all its dependencies are `done` and resumes by itself. Before a task
with `depends_on` continues, the default branch is merged into its branch, so the agents have the code of the
dependencies. A conflict stops the task as `needs_human`. A task keeps its step and its design: if the
dependency changes the design, use `agentctl retry <id>`, which starts over. Adding `depends_on` to a task
that is being worked on doesn't stop it.

A task that stops before it has an MR gets its branch pushed, so you can read the agents' questions and notes:
the message links to `open-questions.md` on it. This is unfinished work without a gate status.

- The branch stays unpushed if it touches [protected paths](security.md) or the push fails. The message then
  says so and has no link to it.
- An open MR never gets unchecked work: its branch isn't pushed, and the MR comment contains the questions.
- Commits you push to the branch are kept. The agents continue from them, or the task stops if they conflict
  with newer agent work. They don't resume the task; the backlog edit or `agentctl resume <id>` does.
- `agentctl drop` leaves the pushed branch on the git server; delete it there. `agentctl retry` starts over and
  overwrites it, including your commits.
- If your project has CI that runs on every push, it also runs for these branches.

## The test gate (why it replaces GitLab CI)

`gate.py` runs `stack.commands.install`, then each `gate.steps` command, in a **fresh checkout of the
exact commit**, made by the runner user from a bundle (`agentkit-runner-exec exec`). It never uses an
agent's working tree, and the commands come from the orchestrator's (default-branch) profile, never from
the commit under test. Each step's timeout is the remaining gate
budget, out of `gate.timeout_minutes`. If the commit touches `playbook_dir` (compared with the default
branch), `agentkit-infra-check` becomes a required step. The gate posts commit status `gate.status_name`
as `running`, then `success` or `failed`, with a description such as
`runner-reported: lint ✓ unit ✓ e2e ✗ (3 failed)`, truncated to 255 characters (140 on GitHub, where
`running` shows as pending). Logs go to `.agents/logs/gate-<ref>-<sha>-<ts>.log` and results to
`gate_runs`.

Why there is no GitLab CI or GitHub Actions:

- **No runners** to host, register, secure or pay for. The gate runs where the toolchain already is.
- **An independent check:** QA is an LLM grading the work, and the gate is plain commands with exit
  codes. An MR is opened, and a rebased MR is pushed, only when **both** are green.
- **The result still shows on the MR:** on GitLab the commit status creates an *external* pipeline, and
  "Pipelines must succeed" can use it (see [GitLab offering and tier matrix](integrations.md#gitlab-offering-and-tier-matrix)).
  On GitHub a ruleset can require the status (see [GitHub](integrations.md#github)).

**The gate is advisory.** It runs as the runner user, the same OS user that runs the agents, so an agent
could in principle tamper with what the gate executes or reports (build files, test config, tools in its
home). Hence the `runner-reported:` prefix on the status, a banner in every agent MR, and an MR section
**⚠️ Build/test configuration changed** listing changed paths such as `package.json`, lockfiles,
`*.gradle*` and the Gradle wrapper, `pom.xml`, `pyproject.toml`, `setup.cfg`, `tox.ini`, `conftest.py`,
`Makefile`, `*.config.{js,ts,mjs,cjs}`, vitest/jest/playwright configs, `.agents/profile.yaml` and
`<playbook_dir>/requirements.yml`. Review those changes before trusting a green gate. The wrapper itself
runs `git` and `bash` from `/usr/bin:/bin` (never from the runner's `~/.local/bin`), with
`GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1` and hooks disabled; the steps keep the runner's PATH.

`agentctl gate --local [<ref>]` runs the same gate without reporting a commit status.
`agentctl gate <ref>` reports the status.

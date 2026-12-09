# agent-kit

A generic, headless development team for GitLab projects. Cron runs `claude -p` agents through a fixed
pipeline:

```
backlog/ (you) -> po -> architect -> [infra] -> developer <-> qa -> test gate -> merge request (you merge)
milestone done -> release-manager -> release MR (you merge) -> tag (you) -> local build -> staging deploy
               -> production deploy (after your approval commit)
```

- **Backlog:** Markdown files in `backlog/`. You write them and set their priority.
- **State:** SQLite at `.agents/state/pipeline.db`. You see it through `agentctl status`, Discord and the
  daily summary.
- **GitLab:** branches, merge requests, tags, releases and commit statuses only. It uses no issues, no
  labels and no GitLab CI.
- **Verification:** a test gate that runs locally, with no LLM. It reports its result to GitLab as a
  commit status.
- **Build:** runs locally from a release tag and produces a versioned, checksummed artifact.
- **Deploy:** Ansible playbooks from the release tag, run only through the root-owned `agentkit-deploy`
  as a separate deploy OS user. Staging deploys automatically. Production needs your approval commit.
- **Deployment code:** the infra agent writes it under `deploy.playbook_dir` through merge requests that
  you review. You never write Ansible.
- **Notifications:** Discord webhooks.

The agents are stack-agnostic. Everything about your project lives in `.agents/profile.yaml`. The
pipeline refuses to start until `agentkit-validate` passes.

---

## 1. Prerequisites

On the machine that runs the agents (a VM or devcontainer, see [Security model](#9-security-model)):

| Tool | Why |
|---|---|
| `uv` | installs the tool venv |
| `git` | everything |
| `jq` | `install.sh` merges `.claude/settings.json` |
| `ansible` (`ansible-core` >= 2.16) | `agentkit-deploy`, `agentkit-infra-check`. Install it **system-wide** (apt, or `pipx install --global`), so the deploy user finds it on sudo's `secure_path` |
| `ansible-lint` | `agentkit-infra-check` (production profile) |
| Claude Code (`claude`) | the agents. Log in as the agent OS user |
| your project's toolchain | e.g. JDK + Gradle/Maven, or Node + npm/pnpm. The gate and the build run your profile commands as-is |
| `glab` (optional) | a convenience for you only. The kit itself talks to GitLab over the REST API |
| `docker` (optional) | `agentkit-infra-check` runs the container idempotency test only if Docker is available |

Python 3.11+ must be available to `uv`. If `/usr/bin/python3` is older, `install.sh --system` installs a
managed Python into `/opt/agentkit-python`.

## 2. Install

Installation has two parts.

### 2a. System part (root, once per server)

```bash
git clone <agent-kit-repo> /opt/src/agent-kit     # any location; it is only read during install
cd /opt/src/agent-kit
sudo ./install.sh --system --agent-user agent --deploy-user deploy --project /srv/myapp
```

| Step | Result |
|---|---|
| venv | `/opt/agentkit`, built with `uv venv` + `uv pip install <kit>` (not editable), `chown -R root:root`, `chmod -R go-w` |
| entry points | `agentctl agentkit-orchestrate agentkit-validate agentkit-deploy agentkit-infra-check agentkit-summary agentkit-statusline agentkit-guard agentkit-askpass`, symlinked into `/usr/local/bin` |
| deploy user | system user `deploy` (home `/home/deploy`, 0700), created if missing |
| `/etc/agentkit/deploy.yaml` | `root:root 0644`, with `project_root: /srv/myapp` and `verify_remote: false` (only with `--project`) |
| `/etc/sudoers.d/agentkit` | `root:root 0440`, checked with `visudo -cf` before it is installed (line in [9](#9-security-model)) |
| `/srv/myapp/.agents/deploy-results/` | owned by `deploy`, 0755. Deploy records and deploy logs go here |
| read access for `deploy` | `setfacl -R -m u:deploy:rX` on the project, plus default ACLs on its directories so new files inherit the access. Parent directories get `u:deploy:--x` when needed. Without `setfacl`, the script prints the group-based alternative |
| git | `git config --system --add safe.directory /srv/myapp`, because the deploy user runs git in a repository it does not own |

`--agent-user` defaults to `$SUDO_USER`. Re-running the command is safe. It refreshes the venv, keeps a
`verify_remote: true` that you enabled by hand, and skips steps that are already done. To update the
tool, `git pull` the kit and run the same command again.

After the system part, **as the deploy user**:

```bash
sudo -iu deploy
install -d -m 0700 ~/.ssh && ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ''   # add .pub to the servers
printf '%s\n' "$(openssl rand -base64 32)" > ~/.vault-pass && chmod 0600 ~/.vault-pass
```

Set `deploy.vault_password_file: /home/deploy/.vault-pass` in the profile.

### 2b. Project part (as the agent OS user)

```bash
cd /opt/src/agent-kit
./install.sh /srv/myapp            # add --force to overwrite existing files with the kit's versions
```

| Source | Target |
|---|---|
| `agents/*.md` | `.claude/agents/` |
| `skills/configure-project/` | `.claude/skills/configure-project/` |
| `settings/settings.json` | merged into `.claude/settings.json` with `jq`: objects deep-merged, arrays unioned without duplicates, your scalar values kept (the kit's win only with `--force`) |
| `templates/profile.yaml`, `templates/domain.md` | `.agents/` |
| `templates/backlog/{README.md,task.md}` | `backlog/` |
| `templates/` (without `ansible/`) | `.agents/kit/templates/` (spec templates the agents read) |
| `templates/ansible/` | `.agents/kit/ansible/` (reference roles for the infra agent) |
| — | `specs/`, `.agents/{logs,state,work,reports,artifacts}/` |
| — | `.gitignore` gets `.agents/logs/ .agents/state/ .agents/work/ .agents/reports/ .agents/artifacts/ .agents/deploy-results/` |
| — | `agentctl db init` (SQLite schema) |

Existing files are never overwritten unless you pass `--force`, and re-running the script changes
nothing. Commit `.claude/`, `.agents/profile.yaml`, `.agents/domain.md`, `.agents/kit/`, `backlog/` and
`specs/`. The agents read `.agents/kit/` from their worktrees, so it must be in git.

Next step: **run `claude`, then `/configure-project`.**

## 3. Configure: `/configure-project`

The skill runs interactively, once per project. It proposes values and you confirm them. It never
decides on its own.

1. Inspects the codebase (build files, `package.json`, migrations, compose files, CI files) and proposes
   the `stack`, `gate` and `build` sections.
2. Asks about the rest in small groups: stack, database, testing, commands, gate, release build,
   deployment targets (servers, OS, domains, TLS, SSH user, all plain questions, no Ansible), workflow,
   notifications, models and budget.
3. Writes `.agents/profile.yaml` and `.agents/domain.md`, then has you run `! agentkit-validate`.
4. Deployment bootstrap. If `playbook_dir` is missing or empty, it has you run `! agentctl infra-bootstrap`.
   The infra agent generates the full Ansible set from `.agents/kit/ansible/` on branch `infra/bootstrap`,
   `agentkit-infra-check` runs on it, and an MR is opened for you. After you merge it, the skill walks
   you through `agentctl secrets set <env> <name>` for every secret, then `agentctl provision staging
   --check` and `agentctl provision staging`.
5. Has you try every command: `agentctl gate --local`, `agentctl build --trial`, `agentkit-infra-check`.
6. GitLab: offering and tier, `auth_mode` (see [10](#10-gitlab-offering-and-tier-matrix)), token creation,
   an access check, a check that `human_reviewer` exists, and a test commit status on a throwaway branch.
7. GitLab project settings: protected default branch, protected `v*` tags, "Pipelines must succeed".
8. Discord (see [11](#11-discord-setup)), with one test message per severity.
9. Offers to help write the first backlog tasks.

The project's `settings.json` denies `agentctl`, `agentkit-*`, `git push` and `ansible*` to Claude, so
the skill asks you to run those commands yourself with the `!` prefix.

## 4. Run

### Secrets for cron

Keep the GitLab token and the Discord webhook URLs in one env file outside the repo. It is owned by
root, so the agent user cannot change it, and readable by the agent user's group:

```bash
sudo install -o root -g agent -m 0640 /dev/null /etc/agentkit/agent.env
sudoedit /etc/agentkit/agent.env
```

```sh
export GITLAB_TOKEN=glpat-...
export DISCORD_WEBHOOK_ALERTS=https://discord.com/api/webhooks/...
export DISCORD_WEBHOOK_LOG=https://discord.com/api/webhooks/...
```

The variable names come from `gitlab.token_env` and `notifications.discord.*_webhook_env`.

### Crontab (`crontab -e` as the agent user)

```cron
PATH=/usr/local/bin:/usr/bin:/bin:/home/agent/.local/bin
SHELL=/bin/sh

*/30 * * * * cd /srv/myapp && . /etc/agentkit/agent.env && flock -n .agents/state/lock agentkit-orchestrate
0 8 * * *    cd /srv/myapp && . /etc/agentkit/agent.env && agentkit-summary
```

- `PATH` must contain `/usr/local/bin` (the kit) and the directory of `claude`. Cron's default `PATH`
  contains neither.
- The summary line's time must match `notifications.daily_summary.time` (here `"08:00"`, in the server's
  local time). The summary sends nothing when nothing happened and nothing is waiting.
- `agentctl pause` creates `.agents/state/paused`, and every run exits immediately while that file
  exists. `agentctl unpause` removes it.
- Use `agentkit-orchestrate --dry-run` (or `AGENTKIT_DRY_RUN=1`) to see what a run would do. It prints
  the GitLab API base, the agent identity, the pm decision, the task and release steps, the eligible
  candidates and the WIP count, and changes nothing.

### What one run does

1. `git fetch`, profile and backlog validation (failure: exit 2), `pm` decision (`stop`: exit).
2. **Sync:** checks every task in `review`. A merged MR moves the task to `merged` and removes its
   worktree. An MR closed without merge sends a `needs_human` notification.
3. **Resume blocked tasks:** a task resumes when its backlog file changes on the default branch in a commit
   that is not from `git.agent_email`.
4. **Rebase** open agent MRs onto the default branch, then gate them, then force-push with lease. A
   conflict or a red gate goes back to the developer, then to `needs_human` with an MR comment. An MR
   that you pushed commits to is never rebased.
5. **Release, build and deploy** steps, under `.agents/state/release.lock`.
6. **Continue** tasks that are in progress, from their saved `step`. Every step is checkpointed, so a
   killed run resumes where it stopped.
7. **Start a new task**, only in `normal` mode and only while open agent MRs < `workflow.max_open_mrs`.
   Otherwise it sends `wip_limit_reached`, at most once a day.

Each agent runs inside its task's own worktree, `.agents/work/<id>/` on `feat/<id>`, as:

```
claude -p --agent <role> --model <m> --permission-mode auto --permission-prompts none \
       --max-turns <n> --output-format stream-json --verbose "<prompt>"
```

The run's environment contains `AGENTKIT_ROLE`, `AGENTKIT_TASK`, `AGENTKIT_PROJECT` and `AGENTKIT_WORKTREE`, plus the
agent's git author and committer identity. The stream is logged to
`.agents/logs/<ts>-<id>-<role>.jsonl`. The orchestrator parses the last `STATUS: DONE|BLOCKED|FAIL - ...`
line, `SELECTED:` (po only), `total_cost_usd` and `api_retry` events.

## 5. Pipeline and state machine

**Task steps (`tasks.step`)**

```
planning -> designing -> developing <-> testing -> gating -> review -> merged
     \           \            \             \         \
      +-----------+------------+-------------+---------+--> needs_human | blocked  (-> resume/retry/drop)
                                                                   dropped
```

- **planning:** the po picks one candidate (status `todo`, dependencies `done`, not already in the
  pipeline, sorted by priority, then ID) on `agent/select-<ts>`. The branch is renamed to `feat/<id>` and
  `story.md` is committed.
- **designing:** the architect writes `design.md`, `acceptance.md` (`AC-n`) and, if needed,
  `infra-request.md`. If there is an infra request, or the task is `type: infra`, the infra agent runs
  next and `agentkit-infra-check` must pass. A red check goes back to infra, up to `max_qa_retries` rounds.
- **developing / testing:** developer, then qa. `qa-report.md` starts with `PASS` or `FAIL`. There are
  up to `budget.max_qa_retries` rounds. `type: infra` tasks skip this loop.
- **gating:** the deterministic gate runs on the branch head. A red gate writes `gate-report.md`, sends
  `gate_failed_after_qa_pass` and counts as a QA round.
- **review:** the branch is pushed, the gate status is posted on the pushed SHA, and an MR is opened with
  `human_reviewer` as reviewer. Its description is built from `story.md`, `acceptance.md`,
  `qa-report.md`, the gate summary and, when present, `infra-notes.md` ("Deployment changes, action
  needed").
- The developer's final commit sets the task file to `status: done`, so merging the MR completes the
  task atomically.

**Release steps (`releases.step`)**: `release_mr_open -> awaiting_tag -> tagged -> building -> built ->
deploying_staging -> on_staging -> awaiting_production -> deploying_production -> released`, or
`build_failed` / `deploy_failed`. Each of those two stops automation for that release until
`agentctl resume release <version>`.

**Human handoff.** A task in `needs_human` or `blocked`, a failed build or deploy, or a pending
production approval triggers a Discord message with the exact action needed and links. When an MR
exists, the same text is posted as an MR comment that @mentions you. To unblock a task, answer under
`## Clarifications` in its backlog file on the default branch. It then resumes on the next run.

## 6. The test gate (why it replaces GitLab CI)

`gate.py` runs `stack.commands.install`, then each `gate.steps` command, in a **fresh detached worktree
of the exact commit**. It never uses an agent's working tree. Each step's timeout is the remaining gate
budget, out of `gate.timeout_minutes`. If the commit touches `playbook_dir` (compared with the default
branch), `agentkit-infra-check` becomes a required step. The gate posts commit status `gate.status_name`
as `running`, then `success` or `failed`, with a description such as `lint ✓ unit ✓ e2e ✗ (3 failed)`,
truncated to 255 characters. Logs go to `.agents/logs/gate-<ref>-<sha>-<ts>.log` and results to
`gate_runs`.

Why there is no GitLab CI:

- **No runners** to host, register, secure or pay for. The gate runs where the toolchain already is.
- **An independent check:** QA is an LLM grading the work, and the gate is plain commands with exit
  codes. An MR is opened, and a rebased MR is pushed, only when **both** are green.
- **The result still shows on the MR:** the commit status creates an *external* pipeline that GitLab
  displays, and "Pipelines must succeed" can use it (see [10](#10-gitlab-offering-and-tier-matrix)).

`agentctl gate --local [<ref>]` runs the same gate without reporting to GitLab.
`agentctl gate <ref>` reports the status.

## 7. Release, build and deploy

1. All tasks of a `milestone` are `done` on the default branch. The release-manager writes
   `CHANGELOG.md`, the version bump and release notes on `release/<version>`. The gate runs, and the
   **orchestrator** opens the release MR. The release-manager has no `glab` and no push.
2. You merge it. The step becomes `awaiting_tag` and you get a notification.
3. You run `agentctl release tag <version>` with **your own** git credentials. It shows the merge commit,
   creates the annotated tag `v<version>`, pushes it, and creates the GitLab release with the notes.
4. **Build:** the gate runs on the tag first. A red gate is `build_failed`. Then `build.command` runs (via
   `bash -c`, with `{version}` substituted and `build.env` set) in a fresh worktree of the tag. Each
   `build.artifacts` glob must match. A single matching file is stored as a file, several matches as a
   directory. The result is `.agents/artifacts/<version>/<name>` plus `manifest.json` (tag, SHA,
   toolchain versions, a SHA-256 per file). The directory is made read-only, and the manifest checksum
   goes into `releases`. Old artifacts beyond `build.keep_last` are pruned, except deployed ones and
   rollback targets.
5. **Pre-deploy check:** every secret in the tag's `secrets.schema.yml` must be listed in
   `group_vars/<env>/vault.index`, and the tag's provisioning files must match the version last
   provisioned on that environment. Otherwise the release stays at `built` and you get a `needs_human`
   message with the exact `agentctl secrets set ...` / `agentctl provision ...` commands.
6. **Staging:** the deployer agent runs `agentkit-deploy check`, then `run`, then `smoke`. On failure it
   runs `rollback` and `smoke`. On success you get `production_approval_needed`.
7. You run `agentctl approve-production <version>`. It shows what is on staging, asks for confirmation,
   then commits `releases/approvals/<version>-production` as you and pushes it.
8. **Production:** the same artifact, with the same manifest checksum, is deployed. It is never
   rebuilt. The deploy report is attached to the GitLab release and sent to Discord.

**`agentkit-deploy` guarantees:**

- Under sudo, the project root comes only from `/etc/agentkit/deploy.yaml`.
- The profile, playbooks and inventories are read from the **release tag** (`git archive` into a temp
  directory), never from the working tree.
- The `ansible-playbook` argv is built inside the tool, with only `--extra-vars app_version=...` and
  `artifact_dir=...`.
- The artifact is verified against its manifest before every run.
- `run` for production re-checks the approval file and its commit authors.
- Production must get a version that was deployed successfully to staging.
- `rollback` redeploys the previous successful version with that version's own `rollback.yml`.
- `provision` (run only by you through `agentctl provision`) accepts only refs on the default branch.

### Profile examples (`build` and `stack.commands`)

**Spring Boot, Gradle `bootJar`**

```yaml
stack:
  build_tool: gradle
  commands:
    install: ./gradlew --no-daemon dependencies
    build: ./gradlew --no-daemon assemble
    lint: ./gradlew --no-daemon spotlessCheck
    test_unit: ./gradlew --no-daemon test
    test_e2e: ./gradlew --no-daemon integrationTest
    dev_server: ./gradlew bootRun
build:
  command: ./gradlew --no-daemon clean bootJar -Pversion={version}
  artifacts:
    - path: build/libs/*.jar      # disable the plain jar (tasks.jar { enabled = false }) so one file matches
      name: app.jar
```

**Maven multi-module** (CI-friendly versions with `${revision}`)

```yaml
stack:
  build_tool: maven
  commands:
    install: ./mvnw -B -ntp dependency:go-offline
    build: ./mvnw -B -ntp -DskipTests package
    lint: ./mvnw -B -ntp -DskipTests verify -Pcheckstyle
    test_unit: ./mvnw -B -ntp test
    test_e2e: ./mvnw -B -ntp verify -Pe2e
    dev_server: ./mvnw -pl app spring-boot:run
build:
  command: ./mvnw -B -ntp clean package -DskipTests -Drevision={version}
  artifacts:
    - path: app/target/app-*.jar
      name: app.jar
    - path: worker/target/worker-*.jar
      name: worker.jar
```

**Vite / React SPA (`dist/`)**

```yaml
stack:
  build_tool: npm
  commands:
    install: npm ci
    build: npm run build
    lint: npm run lint
    test_unit: npx vitest run
    test_e2e: npx playwright test
    dev_server: npm run dev
build:
  command: npm ci && VITE_APP_VERSION={version} npm run build
  env: {}                          # don't set NODE_ENV=production here: npm ci would skip devDependencies (vite)
  artifacts:
    - path: dist/
      name: web
```

**Next.js server build** (`output: 'standalone'` in `next.config.js`)

```yaml
build:
  command: npm ci && npm run build
  env: {NEXT_TELEMETRY_DISABLED: "1"}
  artifacts:
    - path: .next/standalone/
      name: server
    - path: .next/static/
      name: static
    - path: public/
      name: public
```

Without `standalone`, collect `.next/`, `package.json` and the lockfile, and let the infra agent's role
run `npm ci --omit=dev` on the host.

## 8. `agentctl` reference

All commands accept `--project <path>` (by default the git root of the cwd) and `--dry-run`.

| Command | What it does |
|---|---|
| `agentctl new "<title>" [--no-edit]` | creates `backlog/T-NNNN-<slug>.md` (status `idea`) and opens `$EDITOR` |
| `agentctl status [<id>]` | tasks and releases table. With an ID: runs, gate runs and the blocked reason |
| `agentctl resume <id>` | resumes a blocked or needs_human task from its step |
| `agentctl resume release <version>` | resumes a `build_failed` / `deploy_failed` release |
| `agentctl retry <id> [--yes]` | restarts from planning and discards the branch (asks for confirmation) |
| `agentctl drop <id> [--yes]` | sets `status: dropped` in the backlog file, commits and pushes as you, closes the MR |
| `agentctl pause` / `unpause` | creates or removes `.agents/state/paused` |
| `agentctl release tag <version> [--yes]` | tags the merged release commit, pushes the tag, creates the GitLab release |
| `agentctl approve-production <version> [--yes]` | commits the production approval file as you |
| `agentctl gate [--local] [<ref>]` | runs the gate. `--local` does not report to GitLab |
| `agentctl build --trial [<ref>]` | trial build into a temp directory. Lists the artifacts, stores nothing |
| `agentctl artifacts` | stored artifacts, checksums, and where each one is deployed |
| `agentctl secrets list\|check <env>` | names that are set / missing according to `secrets.schema.yml`. Values are never shown |
| `agentctl secrets set <env> <name>` | prompts without echo, encrypts as the deploy user (`sudo -u deploy ansible-vault`), commits `vault.yml` and `vault.index`, pushes |
| `agentctl provision <env> [--check] [--ref R] [--yes]` | `provision.yml` from the latest tag (or `--ref` on the default branch). Always shows `--check --diff` first. Production asks you to type the environment name. Records the result in SQLite |
| `agentctl infra-bootstrap` | runs the infra agent in bootstrap mode and opens the `infra/bootstrap` MR |
| `agentctl logs <id>` | lists a task's log files |
| `agentctl pm` | prints the pm decision as JSON |
| `agentctl db init\|migrate` | creates or migrates the SQLite schema |

Other entry points: `agentkit-validate`, `agentkit-orchestrate [--dry-run] [-v]`, `agentkit-summary
[--dry-run]`, `agentkit-infra-check`, and `agentkit-deploy check|run|smoke|rollback|provision`. Exit
codes: 0 = success or nothing to do, 1 = handled failure, 2 = configuration error.

`agentctl secrets set` and `agentctl provision` run `sudo -u deploy ...`, so **your** account needs
general sudo rights, or you run them as the deploy user. The agent user's sudoers rule does not cover
`provision` or `ansible-vault`.

## 9. Security model

**Run it like this:**

- Run the agents as a dedicated **non-root** OS user (`agent`), inside a VM or devcontainer that holds
  nothing else of value.
- Install the tool **root-owned and read-only** (`/opt/agentkit`, `/usr/local/bin`). `agentkit-deploy`
  runs as another user through sudo, so the agent must not be able to change its code.
- Give the agents a **dedicated GitLab identity**: a project access token, or on GitLab.com Free a separate
  bot account with a personal access token. Use the Developer role, the scopes `api` +
  `write_repository`, and an expiry date. Never use your own account.
- **Protect** the default branch (push and merge: Maintainers only, no force push) and `v*` tags (create:
  Maintainers). The agent can push only `feat/*`, `release/*` and `infra/*`. Production approval works
  only because the agent can't push the default branch.
- Make **production credentials** reachable only by the deploy OS user: the SSH key in
  `/home/deploy/.ssh`, and the vault password file `0600 deploy:deploy`.

**The sudoers rule** (`/etc/sudoers.d/agentkit`, `root:root 0440`, checked with `visudo -cf`):

```
agent ALL=(deploy) NOPASSWD: /usr/local/bin/agentkit-deploy check *, /usr/local/bin/agentkit-deploy run *, /usr/local/bin/agentkit-deploy smoke *, /usr/local/bin/agentkit-deploy rollback *
```

The deployer agent calls exactly `sudo -n -u deploy /usr/local/bin/agentkit-deploy <subcommand> <env>
[<version>]`. In sudoers, `*` also matches extra arguments. `agentkit-deploy` rejects them itself
(argparse, plus strict env and version patterns), so the binary is the real boundary, not the sudoers
pattern.

**File permissions:**

| Path | Owner / mode | Why |
|---|---|---|
| `/opt/agentkit`, `/opt/agentkit-python` | `root:root`, `go-w` | the agent can't modify the deploy tool |
| `/usr/local/bin/agentkit-*`, `agentctl` | root-owned symlinks into the venv | — |
| `/etc/agentkit/deploy.yaml` | `root:root 0644` | pins `project_root` (and `verify_remote`) for sudo runs. cwd and env are ignored under sudo |
| `/etc/agentkit/agent.env` | `root:agent 0640` | tokens and webhooks for cron. Readable by the agent user, not writable by it |
| `/etc/sudoers.d/agentkit` | `root:root 0440` | — |
| `/home/deploy` | `deploy 0700` | SSH key, vault password. Agents are also blocked from it by the guard and deny rules |
| `<project>/.agents/deploy-results/` | `deploy 0755` | deploy records (rollback history, staged manifest pins) and deploy logs, written only by the deploy user. The orchestrator reads them into SQLite |
| `<project>` | agent user, plus ACL `u:deploy:rX` | the deploy user reads the git repository, artifacts and `pipeline.db` |

**Defense in depth inside Claude Code** (useful, but **not** a security boundary):

1. **Agent `tools:` lists.** po and architect have no Bash.
2. **`settings.json` deny rules:** `rm -rf`, `git push`, `git tag`, `sqlite3`, `glab`, `ansible*`,
   `agentctl`, `agentkit-*`, `env`/`printenv`, bare shells, `.agents/state` and `.agents/artifacts`,
   `.env*`, keys, vault files and vault passwords, `releases/approvals/`, `~/.ssh`, `/home/deploy`,
   sudoers. **Deny always beats allow**, so the kit doesn't attempt a "deny sudo but allow one sudo form"
   trick, which Claude Code can't express.
3. **`agentkit-guard`**, a root-owned PreToolUse hook. It enforces per-role rules keyed on
   `AGENTKIT_ROLE`, which permission rules cannot do because they apply to every subagent alike:
   - **Writes:** infra writes only `playbook_dir/` and `specs/`. qa writes only test paths and `specs/`.
     po and architect write only `specs/`. Nobody else touches `playbook_dir/`. The deployer writes only
     `.agents/reports/`.
   - **Bash:** each role has its own command allowlist (profile commands, git without
     push/tag/config/remote/worktree, and basic tools). The deployer may run only the exact sudo form
     above. Command substitution is blocked for infra, deployer and release-manager.
   - **Fails closed:** any error in the hook blocks the call.
   - **Human sessions:** with no `AGENTKIT_ROLE` set, the hook allows everything and only the deny rules
     apply.

Bash permission rules and the guard parse **command text**. A determined model can find shell forms
they don't anticipate. Treat them as guard rails against mistakes. The real boundaries are the OS users,
the sudoers rule, root ownership of the tool, the checks inside `agentkit-deploy`, and GitLab branch and
tag protection.

**Residual risks** (know them, then decide):

- **The agent OS user owns the git repository, the artifacts and `.agents/`.** It could rewrite local
  refs or tags, swap an artifact before its first deploy, or rename the deploy-owned `deploy-results/`
  directory, because it owns the parent directory. Mitigations:
  - Set `verify_remote: true` in `/etc/agentkit/deploy.yaml`. `agentkit-deploy` then checks that the
    local tag and default branch match `origin` (`git ls-remote`). The deploy user needs read access to
    the remote for this, e.g. a read-only deploy key in `/home/deploy/.ssh`.
  - After the first successful deploy, the manifest checksum is pinned by a deploy-owned record, and
    production must match what staging got.
- **Agent processes get a scrubbed environment.** `run_agent()` removes every variable whose name
  contains TOKEN, WEBHOOK, SECRET, PASSWORD, API_KEY or PRIVATE_KEY (plus names listed in
  `AGENTKIT_SCRUB_ENV`), keeping only Claude Code's own auth (`ANTHROPIC_API_KEY`,
  `CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_AUTH_TOKEN`). The token still lives in the orchestrator's process
  and the orchestrator runs as the agent OS user, so the env file cron sources (mode 0600) is readable
  by that user. The guard hook and deny rules block agents from reading `.env*`/secret files, but that
  is not an OS boundary, so keep the token's power small: Developer role, protected branches and tags,
  an expiry date. Use a separate Maintainer token for tagging only if the agents can't read it.
- **The profile commands are run via `bash -c`,** by the gate and the build, as the agent user. They are
  human-owned config, so review profile changes in agent MRs.

## 10. GitLab offering and tier matrix

| Topic | GitLab.com Free | GitLab.com Premium/Ultimate | Self-managed (any tier) |
|---|---|---|---|
| Agent identity | `bot_user`: a dedicated account, Developer role, **personal** access token (project access tokens need Premium/Ultimate on .com) | `project_token` recommended (`bot_user` also works) | `project_token` recommended (available on every tier) |
| Token scopes | `api` + `write_repository`, expiry date | same | same |
| MR e-mails | sent by GitLab.com | sent by GitLab.com | only if the instance has SMTP configured |
| TLS | public CA | public CA | may need `gitlab.ca_cert` |

- **Why both scopes:** `api` covers REST (MRs, notes, statuses, tags, releases). `write_repository` is
  needed for git-over-HTTPS pushes with a project token.
- **How pushes authenticate:** over HTTPS through `GIT_ASKPASS=agentkit-askpass`, which prints the token
  from `token_env`. The token is never written to argv or to disk. SSH remotes work unchanged.
- **The kit doesn't depend on `glab`.** The orchestrator uses REST for MRs, comments, statuses, tags,
  releases and user lookup.

**"Pipelines must succeed"** (Settings, then Merge requests, then Merge checks):

- External commit statuses create an external pipeline, and that pipeline **counts**. A red gate blocks
  the merge.
- A commit with **no pipeline at all blocks** the merge. Your own MRs then need a status:
  `agentctl gate <ref>` posts one. Or commit backlog edits directly to the default branch.
- **Merge request pipelines take precedence** over branch and external pipelines. If a `.gitlab-ci.yml`
  still creates MR pipelines, their result decides instead of the gate.

Confirm this behavior on your instance (step 6 of `/configure-project`) before you enable the check.

## 11. Discord setup

1. Create two channels, e.g. `#agent-alerts` and `#agent-log`.
2. For each channel: Edit Channel, then Integrations, then Webhooks, then New Webhook, then **Copy
   Webhook URL**.
3. Put the URLs in `/etc/agentkit/agent.env` as `DISCORD_WEBHOOK_ALERTS` and `DISCORD_WEBHOOK_LOG` (or
   whatever names the profile uses). They are secrets: never put them in the repo.
4. Your user ID: User Settings, then Advanced, then **Developer Mode** on. Then right-click your name and
   choose **Copy User ID**. Put it in `notifications.discord.mention_user_id`.
5. On your phone, set `#agent-alerts` notifications to **All Messages**.

Routing:

| Severity | Channel | Mention | Color |
|---|---|---|---|
| `critical` | alerts | yes | red |
| `high` | alerts | yes | orange |
| `normal` | alerts | no | yellow |
| `low` | log | no | grey |

- Mentions use `allowed_mentions`, so only you get pinged.
- The same event for the same subject is sent at most once per 6 hours.
- On HTTP 429 the notifier waits `retry_after` once and retries.
- Notification errors never fail the pipeline.
- The channel logic sits behind one interface (`notify.py`). `notifications.channel: none` turns
  notifications off.

## 12. Rate limits and the `pm` data source

`pm.py` makes the resource decisions without an LLM: `normal`, `qa_only` or `stop`, plus the model for
each role. Run `agentctl pm` to see it.

- **`budget.usage_source: none`** (the default). This was verified on Claude Code 2.1.341: the
  statusline command is **not invoked during `claude -p`**, and the stream-json output has no rate-limit
  fields unless an `api_retry` event occurs. With `none`, pm ignores usage percentages and relies on the
  fallback:
  - When a run's stream contains an `api_retry` event with `error: rate_limit`, `agents.py` writes
    `now + retry_delay_ms` to `.agents/state/pause_until`.
  - Every later run stops until that time has passed.
- **`budget.usage_source: statusline`** is opt-in, for people who keep an interactive Claude Code
  session open:
  - `agentkit-statusline` (configured as the `statusLine` command in `.claude/settings.json`) writes
    `rate_limits.five_hour` / `seven_day` `used_percentage` and `resets_at` to
    `.agents/state/usage.json`.
  - `rate_limits` is present **only for claude.ai subscribers** (Pro/Max), and only refreshes while a
    session is rendering a statusline.
  - If `usage.json` is missing or older than **30 minutes**, pm switches to `qa_only`: no new tasks, only
    QA and fixes. If you enable `statusline` but use Claude Code only occasionally, the pipeline will
    mostly sit in `qa_only`.
  - With fresh data the thresholds apply:
    - weekly >= `weekly_downgrade_dev_at`: the developer model drops to sonnet
    - weekly >= `weekly_qa_only_at`: `qa_only`
    - weekly >= `weekly_stop_at` or 5-hour >= `five_hour_stop_at`: `stop`
- **Builds and deploys** ignore `qa_only`, because they use little or no quota. They still respect `stop`
  and `paused`.

## 13. Troubleshooting

| Symptom | Check |
|---|---|
| Cron does nothing | Check `PATH` in the crontab (`/usr/local/bin` and `claude`), `.agents/logs/agentkit.log`, `.agents/state/paused`, and `agentctl pm` (`stop`? `pause_until`?). Then run `agentkit-orchestrate --dry-run -v` by hand |
| Run exits with code 2 | Run `agentkit-validate`. It prints every missing, `TODO` or invalid field path, plus backlog errors (duplicate ID, unknown status, missing dependency, cycle) |
| Always `qa_only` | You set `usage_source: statusline` without an interactive session. Use `none` (see 12) |
| `GitLab: 401/403` | Token expired or wrong env var name (`gitlab.token_env`), or missing scopes (`api` + `write_repository`). The bot must have the Developer role |
| TLS errors (self-managed) | Set `gitlab.ca_cert` to the CA bundle path. `api_protocol: http` only for lab instances |
| Push rejected | Branch protection: the agent may push `feat/*`, `release/*`, `infra/*` only. With HTTPS remotes, check that `agentkit-askpass` is on `PATH` |
| Agent run blocked with `agentkit-guard: blocked for role ...` | The guard rule is in the message. Add the tool to the profile's `stack.commands` (the developer and qa allowlist is built from their first words), or check the role's write scope |
| `sudo: a password is required` (deployer) | `/etc/sudoers.d/agentkit` is missing or names another user. Run `sudo -l -U agent`. The guard requires the exact form `sudo -n -u deploy /usr/local/bin/agentkit-deploy ...` |
| `agentkit-deploy: /etc/agentkit/deploy.yaml is required when running through sudo` | Re-run `install.sh --system --project <path>` |
| `agentkit-deploy: ... dubious ownership` | Missing `safe.directory`. Re-run the system install |
| `no built artifact recorded for version` (as deploy) | The deploy user can't read `.agents/state/pipeline.db`. Check the ACLs (`getfacl`). SQLite in WAL mode opened read-only also needs the `-wal`/`-shm` files to exist and be readable, which they are while the orchestrator holds the database open |
| `artifact verification failed` | Something changed `.agents/artifacts/<version>`. Investigate before you rebuild. Never "fix" the manifest |
| Release stuck at `built` | Missing secrets or provisioning needed. Follow the commands in the `needs_human` message (`agentctl secrets set`, `agentctl provision`) |
| `X differs from origin` | `verify_remote: true` found a local tag or branch that differs from the remote. Fetch and investigate, because this is exactly what it should catch |
| A blocked task doesn't resume | The backlog edit must land on the **default branch** in a commit not authored by `git.agent_email`, and `workflow.auto_resume_on_backlog_edit` must be true. Otherwise run `agentctl resume <id>` |
| An MR that can't be merged with "Pipelines must succeed" | It has no pipeline. Run `agentctl gate <ref>` (see 10) |
| `install.sh`: `... is not valid JSON` | Fix `.claude/settings.json` by hand, then re-run |

Logs:

- `.agents/logs/agentkit.log` (JSON lines)
- per-agent `.jsonl` streams
- `gate-*.log`, `build-*.log`
- `.agents/deploy-results/logs/deploy-*.log`, with secrets masked

## 14. Differences from the original specification

| Spec | Reality and decision |
|---|---|
| deny + narrow allow for the deployer's sudo call | deny always beats allow, and Bash rules match text. Replaced by the `agentkit-guard` hook plus the OS boundary (sudoers, deploy user) |
| per-agent deny rules | permission rules can't be scoped per subagent. The guard keys on `AGENTKIT_ROLE` |
| `tools: Bash(git *)` in agent frontmatter | `tools:` lists bare tool names. Command limits live in the guard |
| `api_retry` → `retry_after` | the field is `retry_delay_ms`. `pause_until = now + retry_delay_ms` |
| statusline gives usage headless | not invoked in `-p` (verified). Hence `budget.usage_source`, default `none` |
| release-manager runs `glab mr create` | no agent gets `glab`. The orchestrator opens every MR over REST |
| deploy history in SQLite | the deploy user can't trust files the agent writes. `agentkit-deploy` writes `.agents/deploy-results/` (deploy-owned) and the orchestrator ingests it |
| project root of `agentkit-deploy` | pinned in root-owned `/etc/agentkit/deploy.yaml` under sudo |
| `secrets check` reads the vault | the agent user can't decrypt it. `agentctl secrets set` maintains a names-only `vault.index` |
| infra bootstrap from the skill | `agentctl infra-bootstrap` (the skill can't run the agent or push itself) |
| syntax check with the real vault | a dummy vault generated from `secrets.schema.yml` with a throwaway password, in a temp copy |

## 15. Future extensions

- **Stacked MRs:** branch a task from another open agent MR instead of waiting for its merge. Currently
  out of scope, and the rebase logic assumes MRs based on the default branch.
- **Containerized builds:** run `build.command` (and the gate) inside a pinned toolchain image for
  reproducible artifacts. The manifest would then record the image digest.
- **Agent SDK runner:** `agents.py` hides the CLI behind the `AgentRunner` protocol. A runner built on the
  Claude Agent SDK for Python can replace `ClaudeCliRunner` without changing the orchestrator.
- **Other notification channels:** Telegram, Slack or ntfy, as new implementations of the channel
  interface in `notify.py`.

## Development

```bash
uv sync
uv run ruff check && uv run ruff format --check && uv run mypy && uv run pytest
~/.local/bin/shellcheck install.sh
```

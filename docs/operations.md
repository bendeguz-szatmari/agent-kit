# Operations

## Run

### Secrets for cron

Keep the GitLab or GitHub token and the Discord or Slack webhook URLs in one env file outside the repo. It is owned by
root, so the orchestrator user cannot change it, and readable by the orchestrator user's group (never by
`agentkit-runner`):

```bash
sudo install -o root -g orchestrator -m 0640 /dev/null /etc/agentkit/agent.env
sudoedit /etc/agentkit/agent.env
```

```sh
export GITLAB_TOKEN=glpat-...         # forge: gitlab
export GITHUB_TOKEN=github_pat_...    # forge: github (instead of GITLAB_TOKEN)
export DISCORD_WEBHOOK_ALERTS=https://discord.com/api/webhooks/...
export DISCORD_WEBHOOK_LOG=https://discord.com/api/webhooks/...
# notifications.channel: slack (instead of the two Discord lines)
# export SLACK_WEBHOOK_ALERTS=https://hooks.slack.com/services/...
# export SLACK_WEBHOOK_LOG=https://hooks.slack.com/services/...
```

The variable names come from `gitlab.token_env` or `github.token_env` and `notifications.discord.*_webhook_env`
or `notifications.slack.*_webhook_env`.

### Crontab (`crontab -e` as the orchestrator user)

```cron
PATH=/usr/local/bin:/usr/bin:/bin:/home/orchestrator/.local/bin
SHELL=/bin/sh

*/30 * * * * cd /srv/myapp && . /etc/agentkit/agent.env && flock -n .agents/state/lock agentkit-orchestrate
0 8 * * *    cd /srv/myapp && . /etc/agentkit/agent.env && agentkit-summary
# optional: weekly milestone report to the log channel (Monday 08:05)
5 8 * * 1    cd /srv/myapp && . /etc/agentkit/agent.env && agentctl report --post > /dev/null
```

- `PATH` must contain `/usr/local/bin` (the kit). `claude` runs as `agentkit-runner` with sudo's
  `secure_path` plus `~agentkit-runner/.local/bin`.
- The summary line's time must match `notifications.daily_summary.time` (here `"08:00"`, in the server's
  local time). The summary sends nothing when nothing happened and nothing is waiting.
- `agentctl pause` creates `.agents/state/paused`, and every run exits immediately while that file
  exists. `agentctl unpause` removes it.
- Use `agentkit-orchestrate --dry-run` (or `AGENTKIT_DRY_RUN=1`) to see what a run would do. It prints
  the git host's API base, the agent identity, the pm decision, the task and release steps, the eligible
  candidates and the WIP count, and changes nothing.

### Several projects

Every project has its own crontab lines. Offset them, so that the runs don't all start together:

```cron
0,30 * * * *  cd ~/projects/first  && . /etc/agentkit/agent.env && flock -n .agents/state/lock agentkit-orchestrate
15,45 * * * * cd ~/projects/second && . /etc/agentkit/agent.env && flock -n .agents/state/lock agentkit-orchestrate
```

Runs of different projects can still overlap. They share the Claude login and its rate limits, the runner's
memory limit and its Docker daemon, and tests that publish fixed ports can collide. To run only one project
at a time, let every line also wait for one shared lock:

```cron
... && flock -n .agents/state/lock flock ~/agent-kit.lock agentkit-orchestrate
```

All projects read the same `agent.env`. When they need different tokens or webhooks, give each its own
variable and name it in the project's profile, e.g. `token_env: GITLAB_TOKEN_SECOND`.

### What one run does

1. **Disk check:** sends `disk_low` when the disk of the project, the runner's workspaces or the exchange
   directory is at least `notifications.disk_warn_percent` full (default 90), at most every 6 hours per disk.
   Then `git fetch`, profile and backlog validation (failure: exit 2), `pm` decision (`stop`: exit).
2. **Sync:** checks every task with an open MR, also while it is reworked or stopped. A merged MR moves the task to `merged` and removes the
   runner's clone. An MR closed without merge sends a `needs_human` notification.
   Then the runner's leftovers (of failed cleanups, killed runs, closed releases) are removed: every workspace
   and outbox entry that no open task or release needs and that is more than 2 days old.
3. **Resume blocked tasks:** a task resumes when its backlog file changes on the default branch in a commit
   that is not from `git.agent_email`, and every task in its `depends_on` is `done`. Until then it stays
   stopped, without a new message.
4. **Review feedback:** your new comments on an open agent MR send the task back to the agents (see
   [Review feedback](pipeline.md#review-feedback)).
5. **Rebase** open agent MRs onto the default branch, then gate them, then force-push with lease. A
   conflict or a red gate goes back to the developer, then to `needs_human` with an MR comment. An MR
   that you pushed commits to is never rebased.
6. **Release, build and deploy** steps, under `.agents/state/release.lock`.
7. **Continue** tasks that are in progress, from their saved `step`. Every step is checkpointed, so a
   killed run resumes where it stopped.
8. **Start a new task**, only in `normal` mode and only while open agent MRs < `workflow.max_open_mrs`.
   Otherwise it sends `wip_limit_reached`, at most once a day.

Each agent runs **as the runner user** (`agentkit-runner-exec agent`, see [Security model](security.md)) in the
runner's own clone of the task branch, `<runner_root>/<project>/work/<id>/`, as:

```
claude -p --agent <role> --model <m> --permission-mode auto --permission-prompts none \
       --max-turns <n> --output-format stream-json --verbose "<prompt>"
```

The run's environment is built from scratch: `HOME`/`USER`/`PATH` of the runner user, locale, Claude's
own auth variables (local mode only) or the `env_file`, a `TMPDIR` of its own below the runner root, `AGENTKIT_ROLE`, `AGENTKIT_TASK`,
`AGENTKIT_PROJECT` and `AGENTKIT_WORKTREE` (both the runner's clone), plus the agent's git author and
committer identity. Afterwards the runner commits leftovers as the agent and returns the branch as a git
bundle, which the orchestrator fetches. The stream is logged by the orchestrator to
`.agents/logs/<ts>-<id>-<role>.jsonl`. It parses the last `STATUS: DONE|BLOCKED|FAIL - ...` line,
`SELECTED:` (po only), `total_cost_usd`, `rate_limit_event` and `api_retry` events, and reads spec files (QA verdict, infra
request, story areas) with `git show` from its own repository.

## Troubleshooting

| Symptom | Check |
|---|---|
| Cron does nothing | Check `PATH` in the crontab (`/usr/local/bin`), `.agents/logs/agentkit.log`, `.agents/state/paused`, and `agentctl pm` (`stop`? `pause_until`?). Then run `agentkit-orchestrate --dry-run -v` by hand |
| No agent starts, `agentctl pm` says `rate-limited until ...` | The subscription's usage limit is reached. The pipeline continues by itself after that time (see [Rate limits](integrations.md#rate-limits-and-the-pm-data-source)) |
| Run exits with code 2 | Run `agentkit-validate`. It prints every missing, `TODO` or invalid field path, plus backlog errors (duplicate ID, unknown status, missing dependency, cycle) |
| Always `qa_only` | You set `usage_source: statusline` without an interactive session. Use `runs` (see [Rate limits](integrations.md#rate-limits-and-the-pm-data-source)) |
| `GitLab ...: HTTP 401/403` | Token expired or wrong env var name (`gitlab.token_env`), or missing scopes (`api` + `write_repository`). The bot must have the Developer role |
| `GitHub ...: HTTP 401/403/404` | Token expired or wrong env var name (`github.token_env`), the token can't reach the repository (fine-grained: resource owner and repository access), or a missing permission (Contents, Pull requests, Commit statuses). GitHub answers 404 for repositories a token can't see. The agent account needs the Write role |
| TLS errors (self-managed, Enterprise Server) | Set `gitlab.ca_cert` or `github.ca_cert` to the CA bundle path. `api_protocol: http` only for GitLab lab instances |
| Push rejected | Branch protection: the agent may push `feat/*`, `release/*`, `infra/*` only. With HTTPS remotes, check that `agentkit-askpass` is on `PATH` |
| Agent run blocked with `agentkit-guard: blocked for role ...` | The guard rule is in the message. Add the tool to the profile's `stack.commands` (the developer and qa allowlist is built from their first words), or check the role's write scope |
| A command is stopped after 30 minutes | Agents run commands in the foreground for at most 30 minutes (or `agent_timeout_minutes`, if shorter). Set `BASH_DEFAULT_TIMEOUT_MS` and `BASH_MAX_TIMEOUT_MS` in the runner's `env_file` to change it |
| `sudo: a password is required` (deployer) | `/etc/sudoers.d/agentkit` is missing, ignored or names another user. Run `sudo -l -U agentkit-runner` (the deploy rule names the **runner** user now). The guard requires the exact form `sudo -n -u deploy <bin_dir>/agentkit-deploy ...`; the orchestrator puts that prefix into the deployer's prompt |
| `runner agent failed (exit 1): sudo: a password is required` | The orchestrator's rule is missing or ignored. Run `sudo -l -U <orchestrator-user>`; it must list `(agentkit-runner) NOPASSWD: /usr/local/bin/agentkit-runner-exec *` |
| `install.sh`: `/etc/sudoers has no '@includedir /etc/sudoers.d' line` | sudo silently ignores every file in `/etc/sudoers.d` without it, although `visudo -cf` accepts the drop-in on its own. `install.sh --system` adds the line itself; this error means it is still missing afterwards (e.g. `/etc/sudoers` was changed meanwhile, or is managed by configuration management that removed it). Add `@includedir /etc/sudoers.d` with `visudo` (as root), then re-run `install.sh --system`. The script verifies both rules with `sudo -l -U` after installing them |
| `install.sh`: `orchestrator user ... is in an admin group` / `has unrestricted sudo rules` | The orchestrator user must not be an admin. Use the default `orchestrator` (created for you) or another dedicated user with `--orchestrator-user`, or remove the groups/rules shown in the message |
| `runner isolation is OFF` warning | `/etc/agentkit/runner.yaml` is missing: agents run as the orchestrator's own user. Run `install.sh --system` |
| Agent runs fail with an auth/login error | The runner user has no Claude login: `sudo -u agentkit-runner -i claude` (or an `env_file` with `ANTHROPIC_API_KEY`, see [Install](install.md#system-part-root-once-per-server)) |
| Task waits in `gating`, `runner_unavailable` alert, log `gate for ... could not run, will retry` | The runner could not run the gate at all, e.g. `docker unreachable at /run/user/<uid>/docker.sock`. Run `sudo scripts/runner-docker-check.sh` from the agent-kit checkout, then look at the daemon as the runner: `sudo -u agentkit-runner XDG_RUNTIME_DIR=/run/user/$(id -u agentkit-runner) systemctl --user status docker` (and `journalctl --user -u docker`). After a reboot, check that lingering is on: `loginctl show-user agentkit-runner -p Linger`. The next run retries by itself |
| No `disk_low` alert although a disk is full | Profiles that list `notifications.events` send only the listed events: add `disk_low: normal`. A Docker data directory on a disk of its own is not checked, and nothing is checked while the project is paused |
| `disk_low` alert, or the system disk fills up with workspaces, caches or the agents' downloads | Move the runner root to a larger disk: `sudo ./install.sh --update --runner-root DIR`, see [Moving the workspaces](install.md#moving-the-workspaces-to-another-disk) |
| Log `could not remove all of these leftovers in ...` | Containers can leave files in a workspace that only their own users may delete. Every run tries again. Delete the named entries yourself with `sudo rm -rf` |
| Disk fills up with Docker images | The daily `agentkit-docker-prune.timer` of `agentkit-runner` removes unused images after 7 days (`systemctl --user list-timers` as the runner). To move the data to a larger disk, re-run `install.sh --system --docker-data-dir DIR` with a new, empty directory |
| Testcontainers can't start Ryuk, or can't connect to its containers | Run `sudo scripts/runner-docker-check.sh`. If only the socket check fails, add `TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/run/user/<uid>/docker.sock` to the runner's env file. `TESTCONTAINERS_RYUK_DISABLED=true` works too, but then the prune timer is the only cleanup |
| `agentkit-deploy: deploy is not set up for project ...` | Turn it on: `sudo ./install.sh --update --project <path> --deploy --remote-url <git-url>` |
| `agentkit-deploy` reports invalid arguments (exit 2) after an update | The project still has the old deployer agent: commit and push the updated kit files |
| `agentkit-deploy: cannot sync the deploy mirror of ...` | The deploy user can't read `remote_url`. Check its deploy key / known_hosts (`sudo -iu deploy git ls-remote <url>`) or `token_file` |
| `no built artifact recorded for version` (as deploy) | The deploy user can't read `.agents/state/pipeline.db`. Check the ACLs (`getfacl`). SQLite in WAL mode opened read-only also needs the `-wal`/`-shm` files to exist and be readable, which they are while the orchestrator holds the database open |
| `artifact verification failed` / `symlink or special file` | Something changed `.agents/artifacts/<version>` (or the build produced a symlink). Investigate before you rebuild. Never "fix" the manifest |
| Release stuck at `built` | Missing secrets or provisioning needed. Follow the commands in the `needs_human` message (`agentctl secrets set`, `agentctl provision`) |
| `tag vX not found on the remote` | The tag exists only locally. Push it (`agentctl release tag` does) |
| `... deploys only the artifact copy staged by an earlier successful deploy ...` | Production was requested for a version that never went through an `approval: auto` environment. Deploy to staging first |
| A blocked task doesn't resume | The backlog edit must land on the **default branch** in a commit not authored by `git.agent_email`, and `workflow.auto_resume_on_backlog_edit` must be true. Otherwise run `agentctl resume <id>` |
| `agentctl status` shows `waiting for T-...` | A task in `depends_on` is not done. The task goes on by itself once it is merged. A dependency marked `(dropped)` never gets done: take it out of `depends_on` |
| A task stops with "could not be merged into" in the reason | The default branch, with the code of its dependencies, conflicts with the task branch. `agentctl resume <id> --force` continues without that code, `agentctl retry <id>` starts over from the default branch and discards the branch |
| The agents don't react to a review comment | Only comments by `human_reviewer` count, `review_settle_minutes` after the last one, and only while the task is in `review` (`agentctl status`). A stopped task needs `agentctl resume` first; then its open comments are picked up. `workflow.address_review_feedback` must be true |
| An MR that can't be merged with "Pipelines must succeed" | It has no pipeline. Run `agentctl gate <ref>` (see [GitLab](integrations.md#gitlab-offering-and-tier-matrix)) |
| A GitHub pull request waits for the required gate status | It has no status. Run `agentctl gate <ref>` (see [GitHub](integrations.md#github)) |
| A task stops with "GitHub Actions workflows" in the reason | The agent branch changed `.github/workflows/` or `.github/actions/`. Make that change yourself on the default branch, remove it from the branch, then `agentctl resume <id>` |
| A task stops with "design material" in the reason | The agent branch changed `design/`, which only you change. Remove that change from the branch (or make it yourself on the default branch), then `agentctl resume <id>` |
| `install.sh`: `... is not valid JSON` | Fix `.claude/settings.json` by hand, then re-run |

Logs:

- `.agents/logs/agentkit.log` (JSON lines)
- per-agent `.jsonl` streams
- `gate-*.log`, `build-*.log`
- `<state_dir>/logs/deploy-*.log` (`/var/lib/agentkit/<project>/logs/`), with secrets masked

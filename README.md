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

## Quickstart: from a fresh server to a running pipeline

The whole path from a fresh Linux server to a running pipeline. Each step depends on the one before; the
details are in the linked sections.

1. **Use a dedicated VM or server**, not a workstation. The installer prepares the rest
   ([Server preparation](docs/install.md#server-preparation-done-by---system)): it creates the **orchestrator user** (the
   one cron runs as; default `orchestrator`, change it with `--orchestrator-user`), closes its home to other
   users and adds `@includedir /etc/sudoers.d` to `/etc/sudoers` if it is missing.
2. **System install, first run (root).** Installs missing prerequisites, the tool, the users and the sudo
   rules ([System part](docs/install.md#system-part-root-once-per-server)). Preview the plan first with `--print-deps`.
   ```bash
   git clone https://github.com/bendeguz-szatmari/agent-kit.git /opt/src/agent-kit   # any path, as root
   sudo /opt/src/agent-kit/install.sh --system --yes --install-claude \
     --extra-packages "<your toolchain, e.g. openjdk-21-jdk maven>" --deploy-user deploy
   ```
3. **Get the project, then finish the system install (root).** Clone your GitLab project as the orchestrator
   user, then re-run the command with the project (it is idempotent; already-done steps are skipped):
   ```bash
   sudo -iu orchestrator git clone <your GitLab project> /home/orchestrator/projects/myapp
   sudo /opt/src/agent-kit/install.sh --system --yes --install-claude \
     --extra-packages "<your toolchain, e.g. openjdk-21-jdk maven>" --deploy-user deploy \
     --project /home/orchestrator/projects/myapp \
     --remote-url <git URL the deploy user can read>
   ```
   If the orchestrator user and the project already exist, the single second command is enough. Read the
   output: it verifies both sudo rules with `sudo -l -U` and warns about anything it could not fix.
4. **Log the runner in to Claude (interactive, once).**
   ```bash
   sudo -u agentkit-runner -i claude                                # subscription login, or configure
                                                                    # ~/.claude/settings.json (e.g. Foundry)
   sudo -u agentkit-runner -i claude -p --model haiku "reply ok"    # headless check
   ```
5. **Give the deploy user its credentials (root).** In the deploy user's home: the SSH key for the target
   hosts (`.ssh/`, 0700), and the vault password file (0600) at the path you will set as
   `deploy.vault_password_file`. The deploy user also needs read access to `--remote-url`: a read-only
   deploy key, or `token_file:` in `/etc/agentkit/deploy.yaml` ([Release, build and deploy](docs/release-deploy.md)).
6. **Project part and configuration (orchestrator user).**
   ```bash
   /opt/src/agent-kit/install.sh /home/orchestrator/projects/myapp      # 2b
   cd /home/orchestrator/projects/myapp && claude                       # then: /configure-project
   ```
   `/configure-project` ([Configure](docs/configure.md#configure-project)) walks you through the profile, the GitLab token
   and project settings, Discord, the deployment bootstrap MR, `agentctl secrets set` and
   `agentctl provision staging --check`. Commit and push the installed files (`.claude/`,
   `.agents/profile.yaml`, `.agents/domain.md`, `.agents/kit/`, `backlog/`) to the default branch: the runner
   only sees what is on it.
7. **Plan the work.** Put your product description in `.agents/product.md`, run `/plan-backlog`, review and
   push the proposed tasks, then `agentctl promote 0.1.0` ([From product description to backlog](docs/configure.md#from-product-description-to-backlog)).
8. **Secrets and cron (orchestrator user).** Put `GITLAB_TOKEN` and the Discord webhook URLs in a 0600 env file
   ([Secrets for cron](docs/operations.md#secrets-for-cron)). Run `agentkit-orchestrate --dry-run`, then one real
   `agentkit-orchestrate` by hand, then add the crontab lines ([Crontab](docs/operations.md#crontab-crontab--e-as-the-orchestrator-user)).
9. **First days.** Start with one or two small tasks and `workflow.max_open_mrs: 1`. Review every MR
   carefully (the gate result is reported by the runner and is advisory). Use `agentctl status`,
   `agentctl status <id>`, `agentctl logs <id>` and `agentctl report` to follow along, and `agentctl pause` to
   stop at any time.

To update later: `git pull` in the kit checkout and re-run the step 3 command (it is idempotent), then
`install.sh <project>` for new project files.

## Documentation

| Topic | Contents |
|---|---|
| [Install](docs/install.md) | prerequisites, the system part (`--system`), layout options, the project part |
| [Configure](docs/configure.md) | `/configure-project`, from product description to backlog, milestones |
| [Operations](docs/operations.md) | secrets for cron, the crontab, what one run does, troubleshooting |
| [Pipeline](docs/pipeline.md) | task and release state machine, human handoff, the test gate |
| [Release, build and deploy](docs/release-deploy.md) | release flow, `agentkit-deploy` guarantees, profile examples |
| [`agentctl` reference](docs/agentctl.md) | every command and entry point |
| [Security model](docs/security.md) | OS users, sudoers, bundle exchange, permissions, residual risks |
| [GitLab, Discord and rate limits](docs/integrations.md) | GitLab tier matrix, Discord setup, the `pm` data source |
| [Design notes](docs/design-notes.md) | differences from the original specification, future extensions |
| [Development](docs/development.md) | lint, type check and tests |

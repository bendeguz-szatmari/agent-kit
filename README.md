# agent-kit

A generic, headless development team for GitLab and GitHub projects. Cron runs `claude -p` agents through a fixed
pipeline:

```
backlog/ (you) -> po -> architect -> [infra] -> developer <-> qa -> test gate -> MR/PR (you review, merge)
                                               ^------ your comments -----'
milestone done -> release-manager -> release MR/PR (you merge) -> tag (you) -> local build -> staging deploy
               -> production deploy (after your approval commit)
```

- **Backlog:** Markdown files in `backlog/`. You write them and set their priority. Mockups and design
  rules go in `design/`, which the agents read but never change.
- **State:** SQLite at `.agents/state/pipeline.db`. You see it through `agentctl status`, Discord or Slack and the
  daily summary.
- **Git host:** GitLab (GitLab.com or self-managed) or GitHub (github.com or Enterprise Server), named
  in the profile as `forge`. The kit uses branches, merge or pull requests, tags, releases and commit
  statuses only: no issues, no labels, no GitLab CI or GitHub Actions. "MR" in these docs means a GitLab
  merge request or a GitHub pull request.
- **Verification:** a test gate that runs locally, with no LLM. It reports its result to the git host as a
  commit status.
- **Build:** runs locally from a release tag and produces a versioned, checksummed artifact.
- **Deploy:** Ansible playbooks from the release tag, run only through the root-owned `agentkit-deploy`
  as a separate deploy OS user. Staging deploys automatically. Production needs your approval commit.
- **Deployment code:** the infra agent writes it under `deploy.playbook_dir` through merge requests that
  you review. You never write Ansible.
- **Notifications:** Discord or Slack webhooks: an alerts channel that mentions you, and a log channel.

The agents are stack-agnostic. Everything about your project lives in `.agents/profile.yaml`. The
pipeline refuses to start until `agentkit-validate` passes.

## Quickstart: from a fresh server to a running pipeline

Each step depends on the one before; the details are in the linked docs.

1. **Use a dedicated VM or server** running a [supported Linux distribution](docs/install.md#prerequisites),
   not a workstation. The installer prepares the rest, including the **orchestrator user** that cron runs as
   (default `orchestrator`, change it with `--orchestrator-user`).
2. **Install (root).** Without options, the installer asks for what it needs, explains every step and confirms
   once ([Interactive install](docs/install.md#interactive-install)). It installs missing prerequisites, the
   tool, the users and the sudo rules, clones your project and adds agent-kit's files to it.
   ```bash
   git clone https://github.com/bendeguz-szatmari/agent-kit.git /opt/src/agent-kit   # any path, as root
   sudo /opt/src/agent-kit/install.sh
   ```
   It ends with a checklist of the steps below.
3. **Or install with options (for scripts).** The same without questions, in place of step 2: the system part,
   your project, the system part again with the project, then the project part. Preview with `--print-deps`.
   ```bash
   sudo /opt/src/agent-kit/install.sh --system --yes --install-claude \
     --extra-packages "<your toolchain, e.g. openjdk-21-jdk maven>" --deploy-user deploy
   sudo -iu orchestrator git clone <your GitLab or GitHub project> /home/orchestrator/projects/myapp
   sudo /opt/src/agent-kit/install.sh --system --yes --install-claude \
     --extra-packages "<your toolchain, e.g. openjdk-21-jdk maven>" --deploy-user deploy \
     --project /home/orchestrator/projects/myapp \
     --remote-url <git URL the deploy user can read>
   sudo -iu orchestrator /opt/src/agent-kit/install.sh /home/orchestrator/projects/myapp
   ```
   Read the output: it verifies both sudo rules with `sudo -l -U` and warns about anything it could not fix.
   Both ways give the runner its own rootless Docker for tests that start containers (`--no-docker` skips
   it, `--docker-data-dir` moves the images to a larger disk; see
   [Rootless Docker](docs/install.md#rootless-docker-for-the-runner)). `--runner-root` puts the agents'
   workspaces and temp files on another disk, also [later](docs/install.md#moving-the-workspaces-to-another-disk).
4. **Log the runner in to Claude (interactive, once).**
   ```bash
   sudo -u agentkit-runner -i claude                                # subscription login, or configure
                                                                    # ~/.claude/settings.json (e.g. Foundry)
   sudo -u agentkit-runner -i claude -p --model haiku "reply ok"    # headless check
   ```
5. **Give the deploy user its credentials (root):** the SSH key for the target hosts, the vault password
   file and read access to `--remote-url` ([Credentials](docs/install.md#credentials-after-the-system-part)).
6. **Configure the project (orchestrator user).**
   ```bash
   cd /home/orchestrator/projects/myapp && claude                       # then: /configure-project
   ```
   [`/configure-project`](docs/configure.md#configure-project) walks you through the profile, GitLab or GitHub,
   Discord, the deployment bootstrap MR, secrets and a staging provisioning check. Commit and push the
   [installed files](docs/install.md#project-part-as-the-orchestrator-os-user) to the default branch: the
   runner only sees what is on it.
7. **Plan the work.** Put your product description in `.agents/product.md`, run `/plan-backlog`, review and
   push the proposed tasks, then `agentctl promote 0.1.0`
   ([From product description to backlog](docs/configure.md#from-product-description-to-backlog)).
8. **Secrets and cron (orchestrator user).** Put `GITLAB_TOKEN` (or `GITHUB_TOKEN`) and the Discord or Slack webhook URLs in a root-owned
   env file ([Secrets for cron](docs/operations.md#secrets-for-cron)). Run `agentkit-orchestrate --dry-run`,
   then one real `agentkit-orchestrate` by hand, then add the
   [crontab lines](docs/operations.md#crontab-crontab--e-as-the-orchestrator-user).
9. **First days.** Start with one or two small tasks and `workflow.max_open_mrs: 1`. Review every MR
   carefully (the gate result is reported by the runner and is advisory). Use `agentctl status`,
   `agentctl status <id>`, `agentctl logs <id>` and `agentctl report` to follow along, and `agentctl pause` to
   stop at any time.

To update later, run `sudo ./install.sh` again and choose Upgrade: it pulls the kit, lets you review the
options and offers to commit and push the changed project files. For scripts, pull the kit checkout and run
`sudo ./install.sh --update --yes`. Both reuse the install's options, back up the pipeline state and the agent files, and refresh both parts (see [Updating](docs/install.md#updating)).

To run more projects on the same install, see [Adding another project](docs/install.md#adding-another-project).

## Documentation

| Topic | Contents |
|---|---|
| [Install](docs/install.md) | prerequisites, interactive install, `--system` options and steps, layout options, credentials, the project part, updating |
| [Configure](docs/configure.md) | `/configure-project`, from product description to backlog, milestones |
| [Operations](docs/operations.md) | secrets for cron, the crontab, what one run does, troubleshooting |
| [Pipeline](docs/pipeline.md) | task and release state machine, human handoff, the test gate |
| [Release, build and deploy](docs/release-deploy.md) | release flow, `agentkit-deploy` guarantees, profile examples |
| [`agentctl` reference](docs/agentctl.md) | every command and entry point |
| [Security model](docs/security.md) | OS users, sudoers, bundle exchange, permissions, residual risks |
| [Git hosts, Discord, Slack and rate limits](docs/integrations.md) | GitLab tier matrix, GitHub tokens and rulesets, Discord and Slack setup, the `pm` data source |
| [Design notes](docs/design-notes.md) | differences from the original specification, future extensions |
| [Development](docs/development.md) | lint, type check, tests, bumping pinned tool versions |

Security issues: see [SECURITY.md](SECURITY.md). License: [MIT](LICENSE).

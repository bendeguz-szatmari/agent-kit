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

On the machine that runs the agents (a VM or devcontainer, see [Security model](#9-security-model)), a
supported Linux distribution: Debian/Ubuntu (apt), RHEL/Rocky/AlmaLinux/CentOS/Fedora (dnf),
openSUSE/SLES (zypper) or Arch (pacman). `sudo ./install.sh --system` installs whatever is missing (see
[Prerequisites installed by `--system`](#prerequisites-installed-by---system)):

| Tool | Why | Installed by `--system` |
|---|---|---|
| `git`, `jq`, `sudo`, `acl` (`setfacl`), `curl`, CA certificates, `tar`/`gzip`, `util-linux` (`runuser`), `useradd`, `find` | the installer and the kit | distro packages |
| `python3` (3.11+) | the tool venv | distro package; if it is older than 3.11, uv installs a managed Python into `/opt/agentkit-python` |
| `uv` | builds the venvs | pinned release, SHA-256 checked, into `/usr/local/bin` |
| `ansible` (`ansible-core` >= 2.16) | `agentkit-deploy`, `agentkit-infra-check`. Must be on sudo's `secure_path` for the deploy user | distro package if it is >= 2.16, else pinned into the tools venv |
| `ansible-lint` | `agentkit-infra-check` (production profile) | pinned, into the tools venv |
| Claude Code (`claude`) | the agents. The runner user `agentkit-runner` runs it and logs in **as that user**: `sudo -u agentkit-runner -i claude` | only with `--install-claude` (official installer, run as `agentkit-runner`) |
| your project's toolchain | e.g. JDK + Gradle/Maven, or Node + npm/pnpm. The gate and the build run your profile commands as-is | only what you list in `--extra-packages` |
| `glab` (optional) | a convenience for you only. The kit itself talks to GitLab over the REST API | no |
| `docker` (optional) | `agentkit-infra-check` runs the container idempotency test only if Docker is available | no |

/etc/sudoers must include `/etc/sudoers.d` (`@includedir /etc/sudoers.d`, the default on every supported
distribution). If the line is missing, `install.sh --system` adds it (checked with `visudo -cf` first) and
changes nothing else in the file.

## 2. Install

### Server setup at a glance

The whole path from a fresh Linux server to a running pipeline. Each step depends on the one before; the
details are in the linked sections.

1. **Use a dedicated VM or server**, not a workstation. The installer prepares the rest
   ([Server preparation](#server-preparation-done-by---system)): it creates the **orchestrator user** (the
   one cron runs as; default `orchestrator`, change it with `--orchestrator-user`), closes its home to other
   users and adds `@includedir /etc/sudoers.d` to `/etc/sudoers` if it is missing.
2. **System install, first run (root).** Installs missing prerequisites, the tool, the users and the sudo
   rules ([2a](#2a-system-part-root-once-per-server)). Preview the plan first with `--print-deps`.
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
   deploy key, or `token_file:` in `/etc/agentkit/deploy.yaml` ([7](#7-release-build-and-deploy)).
6. **Project part and configuration (orchestrator user).**
   ```bash
   /opt/src/agent-kit/install.sh /home/orchestrator/projects/myapp      # 2b
   cd /home/orchestrator/projects/myapp && claude                       # then: /configure-project
   ```
   `/configure-project` ([3](#3-configure-configure-project)) walks you through the profile, the GitLab token
   and project settings, Discord, the deployment bootstrap MR, `agentctl secrets set` and
   `agentctl provision staging --check`. Commit and push the installed files (`.claude/`,
   `.agents/profile.yaml`, `.agents/domain.md`, `.agents/kit/`, `backlog/`) to the default branch: the runner
   only sees what is on it.
7. **Plan the work.** Put your product description in `.agents/product.md`, run `/plan-backlog`, review and
   push the proposed tasks, then `agentctl promote 0.1.0` ([3a](#3a-from-product-description-to-backlog)).
8. **Secrets and cron (orchestrator user).** Put `GITLAB_TOKEN` and the Discord webhook URLs in a 0600 env file
   ([Secrets for cron](#secrets-for-cron)). Run `agentkit-orchestrate --dry-run`, then one real
   `agentkit-orchestrate` by hand, then add the crontab lines ([Crontab](#crontab-crontab--e-as-the-orchestrator-user)).
9. **First days.** Start with one or two small tasks and `workflow.max_open_mrs: 1`. Review every MR
   carefully (the gate result is reported by the runner and is advisory). Use `agentctl status`,
   `agentctl status <id>`, `agentctl logs <id>` and `agentctl report` to follow along, and `agentctl pause` to
   stop at any time.

To update later: `git pull` in the kit checkout and re-run the step 3 command (it is idempotent), then
`install.sh <project>` for new project files.

Installation has two parts.

### 2a. System part (root, once per server)

```bash
git clone <agent-kit-repo> /opt/src/agent-kit     # any location; it is only read during install
cd /opt/src/agent-kit
sudo ./install.sh --system [--orchestrator-user orchestrator] --deploy-user deploy --project /srv/myapp \
  --remote-url git@gitlab.example.com:group/myapp.git [--install-claude] [--extra-packages "openjdk-21-jdk"]
```

| Step | Result |
|---|---|
| prerequisites | missing tools installed after confirmation, see [below](#prerequisites-installed-by---system) |
| server preparation | the orchestrator user, its closed home and the sudoers includedir line, see [below](#server-preparation-done-by---system) |
| venv | `/opt/agentkit`, built with `uv venv` + `uv pip install <kit>` (not editable), `chown -R root:root`, `chmod -R go-w` |
| entry points | `agentctl agentkit-orchestrate agentkit-validate agentkit-deploy agentkit-infra-check agentkit-summary agentkit-statusline agentkit-guard agentkit-askpass agentkit-runner-exec`, symlinked into `/usr/local/bin` |
| layout | `<etc-dir>/layout.yaml` (`root:root 0644`) and the generated module `agentkit/_layout.py` inside the root-owned venv, see [Locations](#locations-layout-options) |
| deploy user | system user `deploy` (home from `useradd`'s default home base, usually `/home/deploy`, or `--deploy-home`; 0700), created if missing |
| runner user | system user `agentkit-runner` (home and runner root `/var/lib/agentkit-runner`, 0750, shell `/bin/bash` so `claude` can log in), created if missing. Must not be in the orchestrator's group or in sudo/wheel/adm/docker. ACL `u:<orchestrator>:--x` on its home so the orchestrator can reach the outbox |
| `/etc/agentkit/runner.yaml` | `root:root 0644`: `runner_user`, `runner_root`, `exchange_root` (and an optional `env_file:` line you add, kept on re-runs). Its presence switches the orchestrator to the sudo transport |
| `/var/lib/agentkit/exchange/` | owned by the orchestrator user, 0755: the git bundles it hands to the runner |
| `/etc/agentkit/deploy.yaml` | `root:root 0644`, with `project_root: /srv/myapp`, `remote_url: <--remote-url>` and `state_dir: /var/lib/agentkit/myapp` (only with `--project`; `--remote-url` is then required) |
| `/etc/sudoers.d/agentkit` | `root:root 0440`, checked with `visudo -cf` before it is installed (lines in [9](#9-security-model)) |
| project protection | `chmod o-rwx <project>`; any ACL entry for `agentkit-runner` is removed; the script fails if the runner user can still enter the project |
| `/var/lib/agentkit/myapp/` | the deploy state dir, owned by `deploy`, 0755: deploy records, deploy logs, the bare git mirror `mirror.git` and the staged artifact copies `artifacts/<version>/` |
| read access for `deploy` | `setfacl -R -m u:deploy:rX` on the project (for `.agents/artifacts/` and `pipeline.db`), plus default ACLs on its directories so new files inherit the access. Parent directories get `u:deploy:--x` when needed. Without `setfacl`, the script prints the group-based alternative |
| git | no `safe.directory`: the deploy user never runs git in the project. A stale entry from older versions is removed |

#### Server preparation done by `--system`

Runs right after the prerequisites (so `sudo` and `visudo` exist), before anything else is set up.

| Step | Result |
|---|---|
| orchestrator user | `--orchestrator-user` (default `orchestrator`). Created if missing with `useradd --create-home --shell /bin/bash` (a regular user: it owns the project and the crontab). The script **stops** if the user, new or existing, is in `sudo`/`wheel`/`adm`/`admin`/`docker` or has an unrestricted sudo rule (`(ALL) ALL`, `NOPASSWD: ALL`, as listed by `sudo -l -U`): use a dedicated non-admin user |
| its home | `chmod o-rwx` if other users can enter it (a new home ends up 0750), so the runner user (untrusted code) cannot read world-readable files in it. The deploy user still gets its own traverse ACL to the project |
| `/etc/sudoers` | if it lacks `@includedir /etc/sudoers.d` (or the older `#includedir`), the line is appended to a copy, the copy is checked with `visudo -cf`, and only then installed as `root:root 0440`. Nothing else in the file is touched; if `visudo` rejects the result, the script stops and `/etc/sudoers` is unchanged |

#### Prerequisites installed by `--system`

Before anything else, `--system` checks what is missing (on sudo's `secure_path`: `<bin-dir>`, `/usr/bin`,
`/bin`), prints the plan (`will install: ...`) and asks for confirmation. It installs only what is missing,
so a second run prints `nothing to install`.

| Flag | Effect |
|---|---|
| `--yes`, `-y` | no confirmation prompt. Required when stdin is not a terminal (the script refuses otherwise) |
| `--no-install-deps` | check only: fail with the list of what is missing, install nothing |
| `--print-deps` | print the plan and exit 0. No root needed, changes nothing (as non-root on apt, the distro's ansible-core version may be unknown; the install run checks again) |
| `--install-claude` | after the runner user exists, run the official Claude Code installer (`curl -fsSL https://claude.ai/install.sh \| bash`) **as `agentkit-runner`**, never as root. Skipped if `claude` already resolves for that user. Log in afterwards with `sudo -u agentkit-runner -i claude` |
| `--extra-packages "a b c"` | extra distro packages (your project's toolchain, e.g. `"openjdk-21-jdk maven"`), installed with the same package manager. Names must match `^[A-Za-z0-9.+:_-]+$` and may not start with `-` |

What gets installed where:

- distro packages through `apt-get` (`--no-install-recommends`), `dnf`, `zypper` (`--no-recommends`) or
  `pacman -Syu --needed`. An unknown distribution (by `ID`/`ID_LIKE` in `/etc/os-release`) is not guessed:
  the script lists what is missing and stops.
- `uv` (if missing): the pinned release tarball for the machine (x86_64/aarch64, glibc or musl) from
  `github.com/astral-sh/uv/releases`, checked against a SHA-256 hard-coded in `scripts/deps.sh`, installed as
  `<bin-dir>/uv` and `<bin-dir>/uvx` (`root:root 0755`). No `curl | sh`.
- the tools venv `<prefix>-tools` (default `/opt/agentkit-tools`, root-owned, `go-w`): pinned `ansible-core`
  and `ansible-lint`, on `/usr/bin/python3` if it is 3.11 or 3.12 (ansible-core 2.16 supports up to 3.12),
  else on a managed Python 3.12 in `<prefix>-python`. `ansible-lint` is linked into `<bin-dir>` if it was
  missing; `ansible`, `ansible-playbook`, `ansible-vault`, `ansible-galaxy` and `ansible-config` only if the
  distribution has no ansible-core >= 2.16 (e.g. Debian 12, Rocky 9). Existing regular files in `<bin-dir>`
  are never replaced.

Pinned versions live as constants at the top of `scripts/deps.sh`: `UV_VERSION` with one `UV_SHA256` entry per
target, `ANSIBLE_CORE_VERSION`, `ANSIBLE_LINT_VERSION`. To bump uv, change `UV_VERSION` and replace every
checksum with the value from the release's `uv-<target>.tar.gz.sha256` files; to bump ansible, change the
version constants (ansible-lint's own `ansible-core` requirement must still be met). Re-running `--system`
does not upgrade tools that are already present; remove `<prefix>-tools` or `<bin-dir>/uv` first to pick up a
new pin.

Tested in containers (`tests/docker`, `uv run pytest tests/docker -k ubuntu`; CI runs Ubuntu) on Ubuntu 24.04,
Debian 12, Rocky Linux 9 and Fedora 41.

`--orchestrator-user` defaults to `orchestrator` (`--agent-user` is a deprecated alias). Earlier versions
defaulted to `$SUDO_USER`: when you re-run on an existing install, pass `--orchestrator-user` with the user you
used before, otherwise a new `orchestrator` user is created and the sudo rule moves to it. Re-running the command is safe. It refreshes the venv, keeps a
`token_file:` line that you added by hand, and skips steps that are already done. To update the
tool, `git pull` the kit and run the same command again.

#### Locations (layout options)

All system locations are options of `install.sh --system`. Paths must be absolute, without `..`, spaces or
glob characters. The tables in this README use the defaults.

| Option | Default | Holds |
|---|---|---|
| `--prefix DIR` | `/opt/agentkit` | the root-owned venv (a managed Python, if needed, goes to `<prefix>-python`) |
| `--bin-dir DIR` | `/usr/local/bin` | the entry point symlinks; also the paths in the sudoers rules, sudo's `secure_path`, the deployer's command and the runner transport |
| `--etc-dir DIR` | `/etc/agentkit` | `layout.yaml`, `runner.yaml`, `deploy.yaml`, `agent.env` |
| `--state-dir DIR` | `/var/lib/agentkit` | the exchange dir (`exchange/`) and the deploy state dirs (`<project>/`) |
| `--runner-root DIR` | `/var/lib/agentkit-runner` | the runner user's home and work root. Its parent must be root-owned and not group/world-writable |
| `--deploy-home DIR` | `useradd` default | home of a newly created deploy user |

`./install.sh [options] --print-layout` prints the effective layout and exits (no root needed). Re-running
with other values moves nothing: the script warns about the old locations (read from the previous
`layout.yaml`) and leaves them for you to remove. Use the same options on every re-run.

How the installed tools find the layout (`agentkit.syslayout`): `install.sh --system` writes the effective
layout as generated code (`agentkit/_layout.py`) into the root-owned venv, and the installed tools read it
from there only, never from environment variables, the cwd or a user-writable file. Without that module
(an older install), a process under sudo, as root or from a root-owned package reads only
`/etc/agentkit/layout.yaml`, and only if it is root-owned and not group/world-writable; otherwise the
defaults apply. Only in development (not under sudo, not root, not a root-owned package) may
`AGENTKIT_LAYOUT_FILE` point at another layout file (tests use this).

#### Supported platforms

`install.sh --system` supports Linux distributions only (it uses `useradd`, `runuser`, `getent`, GNU
`stat` and `setfacl`). macOS and the BSDs are not supported for `--system`; development mode (`uv run`,
the test suite, `LocalRunnerTransport`) works there.

After the system part, **as the deploy user**:

```bash
sudo -iu deploy
install -d -m 0700 ~/.ssh && ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ''   # add .pub to the servers
printf '%s\n' "$(openssl rand -base64 32)" > ~/.vault-pass && chmod 0600 ~/.vault-pass
```

Set `deploy.vault_password_file: /home/deploy/.vault-pass` in the profile.

**Once, for the runner user** (it runs every agent; Claude Code needs its own login):

```bash
sudo -u agentkit-runner -i claude          # log in with your subscription, then /exit
```

`sudo` resets the environment (`env_reset`), so an `ANTHROPIC_API_KEY` in the orchestrator's environment
never reaches the agents. API-key users put the key in a file that only the runner user can read and point
`runner.yaml` at it:

```bash
sudo -u agentkit-runner install -m 0600 /dev/null /var/lib/agentkit-runner/.agentkit-env
sudo -u agentkit-runner sh -c 'echo ANTHROPIC_API_KEY=sk-ant-... > /var/lib/agentkit-runner/.agentkit-env'
echo 'env_file: /var/lib/agentkit-runner/.agentkit-env' | sudo tee -a /etc/agentkit/runner.yaml
```

`agentkit-runner-exec` refuses an `env_file` that is a symlink, not owned by the runner user, or not 0600.
The project's toolchain (JDK, Node, uv, ...) must also be usable by `agentkit-runner`: the gate, the build
and `agentkit-infra-check` run as it.

The deploy user also needs **read access to the remote** (`remote_url`), because it keeps its own mirror:

- SSH remote: add a read-only deploy key (`~/.ssh/id_ed25519.pub` of `deploy`, or a separate key) to the
  GitLab project and accept the host key once (`sudo -iu deploy ssh -T git@gitlab.example.com`).
- HTTPS remote: put a read-only token (`read_repository`) in a file owned by `deploy` (mode 0600) and add
  `token_file: /home/deploy/.gitlab-read-token` to `/etc/agentkit/deploy.yaml`. `agentkit-deploy` reads
  it and hands it to git through `agentkit-askpass`.

### 2b. Project part (as the orchestrator OS user)

```bash
cd /opt/src/agent-kit
./install.sh /srv/myapp            # add --force to overwrite existing files with the kit's versions
```

| Source | Target |
|---|---|
| `agents/*.md` | `.claude/agents/` |
| `skills/configure-project/`, `skills/plan-backlog/` | `.claude/skills/` |
| `settings/settings.json` | merged into `.claude/settings.json` with `jq`: objects deep-merged, arrays unioned without duplicates, your scalar values kept (the kit's win only with `--force`) |
| `templates/profile.yaml`, `templates/domain.md`, `templates/product.md` | `.agents/` |
| `templates/backlog/{README.md,task.md}` | `backlog/` |
| `templates/` (without `ansible/`) | `.agents/kit/templates/` (spec templates the agents read) |
| `templates/ansible/` | `.agents/kit/ansible/` (reference roles for the infra agent) |
| — | `specs/`, `.agents/{logs,state,work,reports,artifacts}/` |
| — | `.gitignore` gets `.agents/logs/ .agents/state/ .agents/work/ .agents/reports/ .agents/artifacts/ .agents/deploy-results/ .agents/exchange/ .agents/runner/` (the last two are used only without `runner.yaml`) |
| — | `agentctl db init` (SQLite schema) |

Existing files are never overwritten unless you pass `--force`, and re-running the script changes
nothing. Commit `.claude/`, `.agents/profile.yaml`, `.agents/domain.md`, `.agents/product.md`,
`.agents/kit/`, `backlog/` and `specs/`. The agents read `.agents/kit/` from their clones, so it must be in git.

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
9. Offers to help write the first backlog tasks. For a larger product, use `/plan-backlog` instead (see
   [3a](#3a-from-product-description-to-backlog)).

The project's `settings.json` denies `agentctl`, `agentkit-*`, `git push` and `ansible*` to Claude, so
the skill asks you to run those commands yourself with the `!` prefix.

## 3a. From product description to backlog

You describe the product once, in as much detail as you like; the kit breaks it into milestones and small
tasks, you approve them, and you get one view of what is done and what to check on staging.

1. **Product description.** Put your long description (often drafted with Claude elsewhere) into
   `.agents/product.md`, replacing the skeleton entirely if you like. It is free-form; nothing validates
   it. `.agents/domain.md` stays the short, authoritative summary. The po and architect agents search
   `product.md` for the sections relevant to their task (they never read it end to end), and the task file
   with its `## Clarifications` wins over it.
2. **`/plan-backlog`** (in `claude`, interactive). It reads `product.md`, `domain.md`, the profile,
   `backlog/MILESTONES.md` and every task. It offers to draft `domain.md` while that is still the skeleton
   (shows the diff, asks), proposes milestones (versions `0.1.0`, `0.2.0`, ... with a goal and 2-5 exit
   criteria each) and writes `backlog/MILESTONES.md` after you confirm. Then, milestone by milestone, it
   proposes small vertical-slice tasks (one MR each, with `depends_on`, `areas`, `priority`, and
   `type: infra` where deployment work is needed) as a table, and writes them after your approval, always
   with `status: idea`. It never changes tasks that are not `idea` and commits nothing. Re-run it for the
   next milestone.
3. **Review** the files, run `! agentkit-validate`, then commit and push them to the default branch.
4. **Approve:** `agentctl promote 0.1.0` (or task IDs) sets the `idea` tasks to `todo`, shows the list,
   asks, and commits and pushes as you. Named tasks that are not `idea` are skipped.
5. **Pipeline:** the orchestrator works through the `todo` tasks; you review and merge their MRs.
6. **Report:** `agentctl report [<milestone>]` prints Markdown per milestone: goal and exit criteria,
   counts, a table of tasks (done / in review with the MR / in progress at a step / blocked or needs human
   with the reason / todo / idea / dropped, QA round, gate), the acceptance criteria of done tasks with the
   QA result per criterion, and the release state (staging, production, approval).
7. **Staging checklist:** the report ends with "Check on staging before approving production", a checkbox
   list of every acceptance criterion of every done task, plus deployment changes from `infra-notes.md`
   (new secrets, re-provisioning). The release MR and the `production_approval_needed` message include it.
8. **Approve production** after checking: `agentctl approve-production <version>`.

`backlog/MILESTONES.md` format (checked by `agentkit-validate`: one heading per version, and every task's
`milestone` must be listed):

```markdown
# Milestones

## 0.1.0: Walking skeleton that can be deployed
Exit criteria:
- A visitor can open the home page on staging
- The health check is green on staging

Optional free text.
```

Milestones are three-part versions because the milestone becomes the release version (tag `v0.1.0`), and
deployments compare versions.

## 4. Run

### Secrets for cron

Keep the GitLab token and the Discord webhook URLs in one env file outside the repo. It is owned by
root, so the orchestrator user cannot change it, and readable by the orchestrator user's group (never by
`agentkit-runner`):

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

### Crontab (`crontab -e` as the orchestrator user)

```cron
PATH=/usr/local/bin:/usr/bin:/bin:/home/agent/.local/bin
SHELL=/bin/sh

*/30 * * * * cd /srv/myapp && . /etc/agentkit/agent.env && flock -n .agents/state/lock agentkit-orchestrate
0 8 * * *    cd /srv/myapp && . /etc/agentkit/agent.env && agentkit-summary
# optional: weekly milestone report to the Discord log channel (Monday 08:05)
5 8 * * 1    cd /srv/myapp && . /etc/agentkit/agent.env && agentctl report --post > /dev/null
```

- `PATH` must contain `/usr/local/bin` (the kit). `claude` runs as `agentkit-runner` with sudo's
  `secure_path` plus `~agentkit-runner/.local/bin`.
- The summary line's time must match `notifications.daily_summary.time` (here `"08:00"`, in the server's
  local time). The summary sends nothing when nothing happened and nothing is waiting.
- `agentctl pause` creates `.agents/state/paused`, and every run exits immediately while that file
  exists. `agentctl unpause` removes it.
- Use `agentkit-orchestrate --dry-run` (or `AGENTKIT_DRY_RUN=1`) to see what a run would do. It prints
  the GitLab API base, the agent identity, the pm decision, the task and release steps, the eligible
  candidates and the WIP count, and changes nothing.

### What one run does

1. `git fetch`, profile and backlog validation (failure: exit 2), `pm` decision (`stop`: exit).
2. **Sync:** checks every task in `review`. A merged MR moves the task to `merged` and removes the
   runner's clone. An MR closed without merge sends a `needs_human` notification.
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

Each agent runs **as the runner user** (`agentkit-runner-exec agent`, see [9](#9-security-model)) in the
runner's own clone of the task branch, `<runner_root>/<project>/work/<id>/`, as:

```
claude -p --agent <role> --model <m> --permission-mode auto --permission-prompts none \
       --max-turns <n> --output-format stream-json --verbose "<prompt>"
```

The run's environment is built from scratch: `HOME`/`USER`/`PATH` of the runner user, locale, Claude's
own auth variables (local mode only) or the `env_file`, `AGENTKIT_ROLE`, `AGENTKIT_TASK`,
`AGENTKIT_PROJECT` and `AGENTKIT_WORKTREE` (both the runner's clone), plus the agent's git author and
committer identity. Afterwards the runner commits leftovers as the agent and returns the branch as a git
bundle, which the orchestrator fetches. The stream is logged by the orchestrator to
`.agents/logs/<ts>-<id>-<role>.jsonl`. It parses the last `STATUS: DONE|BLOCKED|FAIL - ...` line,
`SELECTED:` (po only), `total_cost_usd` and `api_retry` events, and reads spec files (QA verdict, infra
request, story areas) with `git show` from its own repository.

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

`gate.py` runs `stack.commands.install`, then each `gate.steps` command, in a **fresh checkout of the
exact commit**, made by the runner user from a bundle (`agentkit-runner-exec exec`). It never uses an
agent's working tree, and the commands come from the orchestrator's (default-branch) profile, never from
the commit under test. Each step's timeout is the remaining gate
budget, out of `gate.timeout_minutes`. If the commit touches `playbook_dir` (compared with the default
branch), `agentkit-infra-check` becomes a required step. The gate posts commit status `gate.status_name`
as `running`, then `success` or `failed`, with a description such as
`runner-reported: lint ✓ unit ✓ e2e ✗ (3 failed)`, truncated to 255 characters. Logs go to `.agents/logs/gate-<ref>-<sha>-<ts>.log` and results to
`gate_runs`.

Why there is no GitLab CI:

- **No runners** to host, register, secure or pay for. The gate runs where the toolchain already is.
- **An independent check:** QA is an LLM grading the work, and the gate is plain commands with exit
  codes. An MR is opened, and a rebased MR is pushed, only when **both** are green.
- **The result still shows on the MR:** the commit status creates an *external* pipeline that GitLab
  displays, and "Pipelines must succeed" can use it (see [10](#10-gitlab-offering-and-tier-matrix)).

**The gate is advisory.** It runs as the runner user, the same OS user that runs the agents, so an agent
could in principle tamper with what the gate executes or reports (build files, test config, tools in its
home). Hence the `runner-reported:` prefix on the status, a banner in every agent MR, and an MR section
**⚠️ Build/test configuration changed** listing changed paths such as `package.json`, lockfiles,
`*.gradle*` and the Gradle wrapper, `pom.xml`, `pyproject.toml`, `setup.cfg`, `tox.ini`, `conftest.py`,
`Makefile`, `*.config.{js,ts,mjs,cjs}`, vitest/jest/playwright configs, `.agents/profile.yaml` and
`<playbook_dir>/requirements.yml`. Review those changes before trusting a green gate. The wrapper itself
runs `git` and `bash` from `/usr/bin:/bin` (never from the runner's `~/.local/bin`), with
`GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1` and hooks disabled; the steps keep the runner's PATH.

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
   `bash -c`, with `{version}` substituted and `build.env` set) as the runner user in a fresh checkout of the
tag. The runner copies the artifacts (regular files and directories only, never through a symlink or out
of the checkout) into its outbox; the orchestrator copies them again without following symlinks. Each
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

- Under sudo, the project root, remote URL and state dir come only from `/etc/agentkit/deploy.yaml`.
- Every git read goes to the deploy-owned **mirror** (`<state_dir>/mirror.git`, cloned and fetched from
  `remote_url` by `agentkit-deploy` itself, with system/global git config disabled). The profile,
  playbooks and inventories come from the **release tag** in the mirror (`git archive` into a temp
  directory); vault files and approvals come from the default branch in the mirror. The project's
  `.git` (local tags, branches, config) is never used.
- The `ansible-playbook` argv is built inside the tool, with only `--extra-vars app_version=...` and
  `artifact_dir=...`. Ansible, `ansible-galaxy` and smoke checks run in a temp directory with an
  environment built from scratch (`PATH`, `HOME`, `LANG` and the `ANSIBLE_*` variables the tool sets);
  `ANSIBLE_CONFIG` is always the tag's `ansible.cfg` (or `/dev/null`).
- The first deploy of a version, which must go to an `approval: auto` environment, copies
  `.agents/artifacts/<version>/` into `<state_dir>/artifacts/<version>/` without following symlinks
  (symlinks and special files are refused), verifies the **copy** against the build's manifest checksum
  and deploys the copy. Every later deploy of that version (production, rollbacks) uses that copy as-is,
  re-verified, never re-copied: production gets exactly the bytes staging got.
- `run` for production re-checks the approval file and its commit authors (no agent identity, and every
  commit that touched it on the default branch's **first-parent** chain), requires a successful deploy
  of the version to an `approval: auto` environment, and refuses when no staged copy exists.
- `run` on an `approval: human` environment refuses a version **older** than the one currently deployed
  there successfully (semantic-version order), so an old approval cannot be replayed to downgrade
  production. `rollback` is the only way back.
- `rollback` redeploys the previous successful version with that version's own `rollback.yml`.
- `check`, `run` and `rollback` take an exclusive lock (`<state_dir>/deploy.lock`) and fail fast when
  another one is running. `run`/`rollback` write a `started` record before Ansible and the final record
  after; a `started` without a result shows as **interrupted** in `agentctl status` and `agentctl artifacts`.
- The caller (the deployer agent, as the runner user) never sees raw Ansible output: `check` (check mode,
  **no** `--diff`), `run` and `rollback` print only `TASK <name> on <host>: changed|failed` lines, the
  `PLAY RECAP` and the exit code. The full output (secrets masked) is logged to `<state_dir>/logs/`
  (`0700`, files `0600`, deploy user only).
- `provision` (run only by you through `agentctl provision`) accepts only refs on the default branch, and
  is the only subcommand that prints full Ansible output and runs check mode with `--diff`.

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
| `agentctl status [<id>]` | tasks and releases table, plus interrupted deploys. With an ID: runs, gate runs and the blocked reason |
| `agentctl resume <id>` | resumes a blocked or needs_human task from its step |
| `agentctl resume release <version>` | resumes a `build_failed` / `deploy_failed` release |
| `agentctl retry <id> [--yes]` | restarts from planning and discards the branch (asks for confirmation) |
| `agentctl drop <id> [--yes]` | sets `status: dropped` in the backlog file, commits and pushes as you, closes the MR |
| `agentctl promote <milestone-or-id>... [--yes]` | sets `status: todo` on the given `idea` tasks (a milestone means all of its `idea` tasks), shows them, asks, then commits and pushes as you on the default branch. Named tasks that are not `idea` are skipped |
| `agentctl report [<milestone>] [--post] [--out FILE]` | Markdown progress per milestone (all by default): tasks, acceptance criteria with QA results, release state, and the staging checklist. `--out` writes a file, `--post` also sends a compact summary to the Discord log channel |
| `agentctl pause` / `unpause` | creates or removes `.agents/state/paused` |
| `agentctl release tag <version> [--yes]` | tags the merged release commit, pushes the tag, creates the GitLab release |
| `agentctl approve-production <version> [--yes]` | commits the production approval file as you |
| `agentctl gate [--local] [<ref>]` | runs the gate. `--local` does not report to GitLab |
| `agentctl build --trial [<ref>]` | trial build into a temp directory. Lists the artifacts, stores nothing |
| `agentctl artifacts` | stored artifacts, checksums, where each one is deployed, and interrupted deploys |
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
general sudo rights, or you run them as the deploy user. The runner user's sudoers rule does not cover
`provision` or `ansible-vault`.

## 9. Security model

**Three OS users.** Untrusted code (every agent, and everything an agent may have written: tests, npm
scripts, Gradle builds, ansible-lint plugins) runs only as the runner user, which holds no secrets.

| User | Runs | Can read | Cannot read |
|---|---|---|---|
| **orchestrator** (O, e.g. `agent`) | cron, `agentkit-orchestrate`, `agentctl`. Never executes repo code | the project (owner), SQLite, `/etc/agentkit/agent.env` (GitLab token, Discord webhooks), the exchange dir, the runner's outbox (traverse ACL + no-follow copies) | `/home/deploy`, the runner's clones and Claude login |
| **runner** (R, `agentkit-runner`) | `agentkit-runner-exec`: every agent (`claude -p`), the gate, the build, `agentkit-infra-check` | its own home/runner root, bundles in `/var/lib/agentkit/exchange/<project>/`, anything world-readable on the host | the project (`o-rwx`, no ACL), `agent.env`, O's process environment (`/proc/<pid>/environ` of another user), `/home/deploy` |
| **deploy** (`deploy`) | `agentkit-deploy` (Ansible) | the project via ACL `u:deploy:rX` (artifacts, `pipeline.db`), its state dir, SSH key, vault password | — |

**The sudoers rules** (`/etc/sudoers.d/agentkit`, `root:root 0440`, generated by `install.sh`, checked
with `visudo -cf`; shown for the default `--bin-dir /usr/local/bin`):

```
Defaults!/usr/local/bin/agentkit-runner-exec env_reset, !env_keep, secure_path="/usr/local/bin:/usr/bin:/bin"
Defaults!/usr/local/bin/agentkit-deploy env_reset, !env_keep, secure_path="/usr/local/bin:/usr/bin:/bin"
Defaults:agent !setenv
Defaults:agentkit-runner !setenv
agent ALL=(agentkit-runner) NOPASSWD: /usr/local/bin/agentkit-runner-exec *
agentkit-runner ALL=(deploy) NOPASSWD: /usr/local/bin/agentkit-deploy check *, /usr/local/bin/agentkit-deploy run *, /usr/local/bin/agentkit-deploy smoke *, /usr/local/bin/agentkit-deploy rollback *
```

- The orchestrator calls exactly `sudo -n -u agentkit-runner /usr/local/bin/agentkit-runner-exec
  <agent|exec|rebase|cleanup>` with cwd `/`, a two-variable environment and a JSON request on stdin.
  `env_reset` + `!env_keep` drop everything else, so the GitLab token never reaches the runner side.
- The deployer agent (running as the runner user) calls exactly `sudo -n -u deploy
  /usr/local/bin/agentkit-deploy <subcommand> <env> [<version>]`; the orchestrator puts this exact prefix
  (with the layout's bin dir) into the deployer's prompt, and the guard accepts only that prefix. The
  orchestrator itself has **no** deploy rule any more.
- The kit's `.claude/settings.json` denies the entry points by name and as `*/<name>`, so the deny rules
  hold for any `--bin-dir`.
- In sudoers `*` also matches extra arguments. Both wrappers reject them (argparse, strict patterns), so
  the binaries are the boundary, not the sudoers patterns.

**`agentkit-runner-exec`** (root-owned like every entry point) reads its configuration only from the
root-owned `/etc/agentkit/runner.yaml`, validates the request strictly (pydantic, unknown fields rejected,
names instead of paths: workspace, task, branch and bundle names are checked against narrow patterns, so
`../` cannot occur) and works only inside `<runner_root>/<project>/` (`work/` 0700 for clones, `outbox/`
0755 for results). Children get an environment built from scratch (runner user's `HOME`/`USER`/`PATH`,
locale, the optional `env_file`).

**The bundle exchange** (the only data path between O and R):

1. O writes `git bundle`s of exactly the refs a request needs into `/var/lib/agentkit/exchange/<project>/`
   (O-owned 0755, files 0644) and deletes them after the call.
2. R fetches them into its own clone (`git fetch <bundle>`; never from O's repository), runs the agent or
   the commands, commits leftovers as the agent identity and writes the branch as a bundle (or build
   artifacts as plain files) into its outbox. Short results (verdict data, step output, the deployer's
   report) return as one validated JSON line on stdout.
3. O copies an outbox file by opening every path component with `O_NOFOLLOW` (regular files and
   directories only, bundles capped at `max_bundle_bytes`), then `git fetch <copy>
   +refs/heads/<branch>:refs/heads/<branch>` with `transfer.fsckObjects`/`fetch.fsckObjects` on and
   submodule recursion off. A bundle is data:
   nothing in R's repository, hooks or config executes as O. O reads spec files (QA verdict, infra request,
   story areas, notes) with `git show` from its own repository, and commits the gate report itself with
   git plumbing (no checkout).
4. Push, merge requests, commit statuses, notifications and SQLite stay with O.

The exchange dir lives under `/var/lib/agentkit/` rather than `<project>/.agents/exchange/` so that the
project can stay completely closed to the runner user (no traverse ACL needed). Without `runner.yaml`
(local mode) both areas are `<project>/.agents/exchange/` and `<project>/.agents/runner/`.

**Run it like this:**

- Install the tool **root-owned and read-only** (`/opt/agentkit`, `/usr/local/bin`). Both wrappers run as
  other users through sudo, so neither the orchestrator nor the runner may be able to change their code.
- Give the orchestrator a **dedicated GitLab identity**: a project access token, or on GitLab.com Free a
  separate bot account with a personal access token. Use the Developer role, the scopes `api` +
  `write_repository`, and an expiry date. Never use your own account.
- **Protect** the default branch (push and merge: Maintainers only, no force push) and `v*` tags (create:
  Maintainers). The orchestrator pushes only `feat/*`, `release/*` and `infra/*`. Production approval
  works only because it can't push the default branch.
- **Merge with merge commits or squash, not fast-forward.** An approval counts only when every commit that
  touched it is on the default branch's first-parent chain, so a file merged in from an agent branch never
  counts; with fast-forward merges agent commits would land on that chain. The orchestrator also refuses
  to push or open any agent MR whose diff touches `releases/approvals/**`, `**/vault.yml` or
  `**/vault.index` (the task goes to `needs_human`). Where your GitLab tier allows it, also protect
  `releases/approvals/` (and the vault files) with CODEOWNERS approval or push rules.
- Make **production credentials** reachable only by the deploy OS user: the SSH key in
  `/home/deploy/.ssh`, and the vault password file `0600 deploy:deploy`.
- Run the whole thing in a VM or devcontainer that holds nothing else of value.

**File permissions:**

| Path | Owner / mode | Why |
|---|---|---|
| `/opt/agentkit`, `/opt/agentkit-python` | `root:root`, `go-w` | nobody but root changes the wrappers |
| `/usr/local/bin/agentkit-*`, `agentctl` | root-owned symlinks into the venv | — |
| `/etc/agentkit/layout.yaml`, `<venv>/…/agentkit/_layout.py` | `root:root 0644` / root-owned venv | the system layout. The installed tools read only the generated module; env vars and the cwd never change where they look |
| `/etc/agentkit/runner.yaml` | `root:root 0644` | runner user, runner root, exchange root, optional `env_file`, optional `max_bundle_bytes` (largest outbox bundle the orchestrator copies back, default 2 GiB). Its presence turns isolation on |
| `/etc/agentkit/deploy.yaml` | `root:root 0644` | pins `project_root`, `remote_url`, `state_dir` (and optional `token_file`) for sudo runs. cwd and env are ignored under sudo |
| `/etc/agentkit/agent.env` | `root:agent 0640` | tokens and webhooks for cron. Readable by the orchestrator user only |
| `/etc/sudoers.d/agentkit` | `root:root 0440` | — |
| `<project>` | orchestrator user, `o-rwx`, plus ACL `u:deploy:rX` | the runner user cannot enter it; the deploy user reads `.agents/artifacts/` (copied, then verified) and `pipeline.db` |
| `/var/lib/agentkit/exchange/<project>/` | orchestrator user 0755, bundles 0644 | the only thing the runner reads from the orchestrator |
| `/var/lib/agentkit-runner/` | `agentkit-runner 0750`, ACL `u:agent:--x` | runner home: Claude login, clones (`<project>/work/`, 0700), outbox (`<project>/outbox/`, 0755) |
| `/home/deploy` | `deploy 0700` | SSH key, vault password |
| `/var/lib/agentkit/<project>/` | `deploy 0755`, records 0644 | the deploy state dir: deploy records (read by the orchestrator), `logs/` (`0700`, files `0600`: full Ansible output, deploy user only), `mirror.git`, staged artifact copies with pinned checksums. Written only by the deploy user |

**Defense in depth inside Claude Code** (useful, but **not** a security boundary):

1. **Agent `tools:` lists.** po and architect have no Bash.
2. **`settings.json` deny rules:** `rm -rf`, `git push`, `git tag`, `sqlite3`, `glab`, `ansible*`,
   `agentctl`, `agentkit-*`, `env`/`printenv`, bare shells, `.agents/state` and `.agents/artifacts`,
   `.env*`, keys, vault files and vault passwords, `releases/approvals/`, `~/.ssh`, `/home/deploy`,
   sudoers. **Deny always beats allow**, so the kit doesn't attempt a "deny sudo but allow one sudo form"
   trick, which Claude Code can't express.
3. **`agentkit-guard`**, a root-owned PreToolUse hook. It enforces per-role rules keyed on
   `AGENTKIT_ROLE` (project and worktree are both the runner's clone):
   - **Writes:** infra writes only `playbook_dir/` and `specs/`. qa writes only test paths and `specs/`.
     po and architect write only `specs/`. Nobody else touches `playbook_dir/`. The deployer writes only
     `.agents/reports/` (returned to the orchestrator as data).
   - **Bash:** each role has its own command allowlist (profile commands, git without
     push/tag/config/remote/worktree and without global options such as `-C`/`-c`/`--git-dir` (only
     `--no-pager`), and basic tools). Output redirections are checked like writes. Paths inside `.git`
     and under `/proc` are blocked for every tool. The deployer may run only the exact sudo form above.
     Command substitution is blocked for infra, deployer and release-manager.
   - **Fails closed:** any error in the hook blocks the call.
   - **Human sessions:** with no `AGENTKIT_ROLE` set, the hook allows everything and only the deny rules
     apply.

**Residual risks** (know them, then decide):

- **Artifacts are not provenance-verified.** The runner user builds them, running agent-written code, so
  it decides what the artifact contains; the manifest checksum only proves that production gets the
  bytes staging got. The runner can't touch `.agents/artifacts/` or SQLite, but a malicious build can
  still produce malicious bytes. **Your staging review is the trust anchor:** approve production only for
  what you checked on staging, and never commit approvals ahead of time. (Future: an independent CI
  rebuild of the tag and a checksum comparison.)
- **The gate is advisory (runner-reported).** It runs as the same OS user as the agents; see
  [6](#6-the-test-gate-why-it-replaces-gitlab-ci). Review build/test configuration changes in every MR.
- **The runner user holds the Claude credential** (its Claude login, or the API key in `env_file`). Any
  agent can read and use it. Use a dedicated account or key with a spending limit, and rotate it if an
  agent misbehaves.
- **Bundles give the runner the full history**, including the encrypted `vault.yml` files. Vault
  ciphertext is only as strong as its password: use a long random vault password (it stays with the
  deploy user).
- **The guard is not a sandbox.** It parses command text, and a determined model can find shell forms it
  does not anticipate. It also reads the profile from the agent's own clone (the branch). The OS users, the
  sudoers rules, the root-owned wrappers, the bundle exchange and the checks in `agentkit-deploy` are the
  boundary.
- **The runner user can read anything world-readable** on the host and use the network. That includes the
  orchestrator's home when it is `755` (a common default): run `chmod 750 ~` for the orchestrator user
  (install.sh warns about it) and give the runner its own Claude Code install. Keep secrets out
  of world-readable files; its own Claude login is readable by every agent (it is the agents' identity).
  Agents of different tasks share the runner user and could interfere with each other's clones.
- **What the runner can still do through the orchestrator:** push agent-authored branches (after the
  gate), via the orchestrator's token, to `feat/*`/`release/*`/`infra/*`; that is the product. Protect
  branches and tags, and review MRs, especially changes to `.agents/profile.yaml` (the gate, build and
  deploy commands come from the default-branch profile once merged).
- **LocalRunnerTransport means no isolation.** Without `/etc/agentkit/runner.yaml` everything runs as the
  orchestrator's own user (dev and tests only; a warning is logged once per run). Children still get a
  from-scratch environment, but an agent can read the token from the orchestrator's process or env file.
- **The deploy user reads the whole project** via its ACL (as before), and the orchestrator keeps the
  GitLab token. Keep the token's power small (Developer role, protected branches and tags, an expiry date).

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
| Cron does nothing | Check `PATH` in the crontab (`/usr/local/bin`), `.agents/logs/agentkit.log`, `.agents/state/paused`, and `agentctl pm` (`stop`? `pause_until`?). Then run `agentkit-orchestrate --dry-run -v` by hand |
| Run exits with code 2 | Run `agentkit-validate`. It prints every missing, `TODO` or invalid field path, plus backlog errors (duplicate ID, unknown status, missing dependency, cycle) |
| Always `qa_only` | You set `usage_source: statusline` without an interactive session. Use `none` (see 12) |
| `GitLab: 401/403` | Token expired or wrong env var name (`gitlab.token_env`), or missing scopes (`api` + `write_repository`). The bot must have the Developer role |
| TLS errors (self-managed) | Set `gitlab.ca_cert` to the CA bundle path. `api_protocol: http` only for lab instances |
| Push rejected | Branch protection: the agent may push `feat/*`, `release/*`, `infra/*` only. With HTTPS remotes, check that `agentkit-askpass` is on `PATH` |
| Agent run blocked with `agentkit-guard: blocked for role ...` | The guard rule is in the message. Add the tool to the profile's `stack.commands` (the developer and qa allowlist is built from their first words), or check the role's write scope |
| `sudo: a password is required` (deployer) | `/etc/sudoers.d/agentkit` is missing, ignored or names another user. Run `sudo -l -U agentkit-runner` (the deploy rule names the **runner** user now). The guard requires the exact form `sudo -n -u deploy <bin_dir>/agentkit-deploy ...`; the orchestrator puts that prefix into the deployer's prompt |
| `runner agent failed (exit 1): sudo: a password is required` | The orchestrator's rule is missing or ignored. Run `sudo -l -U <orchestrator-user>`; it must list `(agentkit-runner) NOPASSWD: /usr/local/bin/agentkit-runner-exec *` |
| `install.sh`: `/etc/sudoers has no '@includedir /etc/sudoers.d' line` | sudo silently ignores every file in `/etc/sudoers.d` without it, although `visudo -cf` accepts the drop-in on its own. `install.sh --system` adds the line itself; this error means it is still missing afterwards (e.g. `/etc/sudoers` was changed meanwhile, or is managed by configuration management that removed it). Add `@includedir /etc/sudoers.d` with `visudo` (as root), then re-run `install.sh --system`. The script verifies both rules with `sudo -l -U` after installing them |
| `install.sh`: `orchestrator user ... is in an admin group` / `has unrestricted sudo rules` | The orchestrator user must not be an admin. Use the default `orchestrator` (created for you) or another dedicated user with `--orchestrator-user`, or remove the groups/rules shown in the message |
| `runner isolation is OFF` warning | `/etc/agentkit/runner.yaml` is missing: agents run as the orchestrator's own user. Run `install.sh --system` |
| Agent runs fail with an auth/login error | The runner user has no Claude login: `sudo -u agentkit-runner -i claude` (or an `env_file` with `ANTHROPIC_API_KEY`, see 2a) |
| `agentkit-deploy: /etc/agentkit/deploy.yaml is required when running through sudo` | Re-run `install.sh --system --project <path>` |
| `agentkit-deploy: cannot sync the deploy mirror of ...` | The deploy user can't read `remote_url`. Check its deploy key / known_hosts (`sudo -iu deploy git ls-remote <url>`) or `token_file` |
| `no built artifact recorded for version` (as deploy) | The deploy user can't read `.agents/state/pipeline.db`. Check the ACLs (`getfacl`). SQLite in WAL mode opened read-only also needs the `-wal`/`-shm` files to exist and be readable, which they are while the orchestrator holds the database open |
| `artifact verification failed` / `symlink or special file` | Something changed `.agents/artifacts/<version>` (or the build produced a symlink). Investigate before you rebuild. Never "fix" the manifest |
| Release stuck at `built` | Missing secrets or provisioning needed. Follow the commands in the `needs_human` message (`agentctl secrets set`, `agentctl provision`) |
| `tag vX not found on the remote` | The tag exists only locally. Push it (`agentctl release tag` does) |
| `... deploys only the artifact copy staged by an earlier successful deploy ...` | Production was requested for a version that never went through an `approval: auto` environment. Deploy to staging first |
| A blocked task doesn't resume | The backlog edit must land on the **default branch** in a commit not authored by `git.agent_email`, and `workflow.auto_resume_on_backlog_edit` must be true. Otherwise run `agentctl resume <id>` |
| An MR that can't be merged with "Pipelines must succeed" | It has no pipeline. Run `agentctl gate <ref>` (see 10) |
| `install.sh`: `... is not valid JSON` | Fix `.claude/settings.json` by hand, then re-run |

Logs:

- `.agents/logs/agentkit.log` (JSON lines)
- per-agent `.jsonl` streams
- `gate-*.log`, `build-*.log`
- `<state_dir>/logs/deploy-*.log` (`/var/lib/agentkit/<project>/logs/`), with secrets masked

## 14. Differences from the original specification

| Spec | Reality and decision |
|---|---|
| deny + narrow allow for the deployer's sudo call | deny always beats allow, and Bash rules match text. Replaced by the `agentkit-guard` hook plus the OS boundary (sudoers, deploy user) |
| per-agent deny rules | permission rules can't be scoped per subagent. The guard keys on `AGENTKIT_ROLE` |
| `tools: Bash(git *)` in agent frontmatter | `tools:` lists bare tool names. Command limits live in the guard |
| `api_retry` → `retry_after` | the field is `retry_delay_ms`. `pause_until = now + retry_delay_ms` |
| statusline gives usage headless | not invoked in `-p` (verified). Hence `budget.usage_source`, default `none` |
| release-manager runs `glab mr create` | no agent gets `glab`. The orchestrator opens every MR over REST |
| deploy history in SQLite | the deploy user can't trust files the agent writes. `agentkit-deploy` writes its own state dir (`/var/lib/agentkit/<project>/`) and the orchestrator ingests it |
| project root of `agentkit-deploy` | pinned in root-owned `/etc/agentkit/deploy.yaml` under sudo |
| `secrets check` reads the vault | the orchestrator user can't decrypt it. `agentctl secrets set` maintains a names-only `vault.index` |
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
~/.local/bin/shellcheck -x install.sh scripts/deps.sh
```

`tests/docker` runs `install.sh --system --yes` in fresh Ubuntu 24.04, Debian 12, Rocky Linux 9 and Fedora 41
containers (network needed, roughly 15 s to 2 min each) and checks that a second run installs nothing. It
is skipped without a working Docker or with `AGENTKIT_SKIP_DOCKER=1`; `-k ubuntu` selects one distribution.

# Install

Installation has two parts: the **system part** (root, once per server) and the **project part** (the
orchestrator user, once per project). One install runs any number of projects, see
[Adding another project](#adding-another-project). The
[quickstart](../README.md#quickstart-from-a-fresh-server-to-a-running-pipeline) shows the order of all steps.
For an existing install, see [Updating](#updating).

## Prerequisites

A machine that holds nothing else of value (a VM or devcontainer, see [Security model](security.md)) running
a supported Linux distribution: Debian/Ubuntu (apt), RHEL/Rocky/AlmaLinux/CentOS/Fedora (dnf), openSUSE/SLES
(zypper) or Arch (pacman). `install.sh --system` uses `useradd`, `runuser`, `getent`, GNU `stat` and
`setfacl`, so macOS and the BSDs are not supported for it; development mode (`uv run`, the test suite,
`LocalRunnerTransport`) works there.

`install.sh --system` installs whatever is missing:

| Tool | Why | Installed by `--system` |
|---|---|---|
| `git`, `jq`, `sudo`, `acl` (`setfacl`), `curl`, CA certificates, `tar`/`gzip`, `util-linux` (`runuser`), `useradd`, `find` | the installer and the kit | distro packages |
| `python3` (3.11+) | the tool venv | distro package; if it is older than 3.11, uv installs a managed Python into `/opt/agentkit-python` |
| `uv` | builds the venvs | pinned release, SHA-256 checked, into `/usr/local/bin` |
| `ansible` (`ansible-core` >= 2.16) | `agentkit-deploy`, `agentkit-infra-check`. Must be on sudo's `secure_path` for the deploy user | distro package if it is >= 2.16, else pinned into the tools venv |
| `ansible-lint` | `agentkit-infra-check` (production profile) | pinned, into the tools venv |
| Claude Code (`claude`) | the agents. The runner user `agentkit-runner` runs it and logs in **as that user**: `sudo -u agentkit-runner -i claude` | only with `--install-claude` (official installer, run as `agentkit-runner`) |
| your project's toolchain | e.g. JDK + Gradle/Maven, or Node + npm/pnpm. The gate and the build run your profile commands as-is | only what you list in `--extra-packages` |
| `glab` / `gh` (optional) | a convenience for you only. The kit itself talks to GitLab or GitHub over the REST API | no |
| Docker with its rootless extras, `uidmap`, `slirp4netns`, `dbus-user-session` | a rootless Docker daemon for `agentkit-runner`, so tests can start containers (Testcontainers, Compose services); `agentkit-infra-check` also uses it for its container idempotency test. See [Rootless Docker for the runner](#rootless-docker-for-the-runner) | yes, from Docker's own repository when `dockerd-rootless-setuptool.sh` is missing (skip with `--no-docker`) |

## Interactive install

```bash
sudo ./install.sh
```

Without options and on a terminal, the installer asks for the options below and explains each question. It
then shows a summary: your choices, the prerequisites it will install, the numbered steps and the same install
as commands with options. Nothing is installed before you confirm. Each step prints what it does and why.

It covers the system part, cloning the project (or using a checkout that is on the server) and the project
part, also for a new [admin repo](#admin-repo-mode), and ends with a checklist of what is left for you: logins,
credentials, `/configure-project` and cron.

- **Private repositories.** A new orchestrator user has no access to them yet. When the clone fails, you can
  have an SSH key created and shown, try again, change the URL, or skip the project and add it later.
- **URLs with a token in them** are refused, because the options are saved in a file every user can read.
- **If it stops half-way,** fix the problem and run it again: finished steps are recognised, and the questions
  are asked again.
- **On a server that has agent-kit,** it offers to [upgrade](#updating) or to run the questions again with your
  saved answers. The questions can also [add another project](#adding-another-project). For a non-default etc dir, run `sudo ./install.sh --etc-dir DIR`.

## System part (root, once per server)

```bash
sudo ./install.sh --system [options]
```

| Option | Effect |
|---|---|
| `--orchestrator-user USER` | the OS user that runs cron and `agentctl` and holds the GitLab or GitHub token and webhooks. Default `orchestrator`, created if missing; must not be an admin (see [Server preparation](#server-preparation-done-by---system)). `--agent-user` is a deprecated alias |
| `--deploy-user USER` | the OS user that runs Ansible. Default `deploy`, created if missing |
| `--project PATH` | the project checkout; registers it, writes its deploy config and sets up its permissions. Requires `--remote-url` (or `--no-deploy`). Other registered projects stay as they are |
| `--remote-url URL` | the git URL the deploy user mirrors from (it needs read access, see [Credentials](#credentials-after-the-system-part)) |
| `--install-claude` | after the runner user exists, run the official Claude Code installer (`curl -fsSL https://claude.ai/install.sh \| bash`) **as `agentkit-runner`**, never as root. Skipped if `claude` already resolves for that user |
| `--extra-packages "a b c"` | extra distro packages (your project's toolchain, e.g. `"openjdk-21-jdk maven"`), installed with the same package manager. Names must match `^[A-Za-z0-9.+:_-]+$` and may not start with `-` |
| `--no-deploy` | for this project no deploy config, deploy state dir or deploy ACLs, and `--remote-url` becomes optional. Without any project that deploys there is no deploy user and no deploy sudo rule either. For profiles without `build`/`deploy` (tasks end at the merged MR, see [Deploy is optional](configure.md#deploy-is-optional)). Switching a project to it renames its deploy config to `<name>.yaml.disabled` and deletes nothing; `--deploy` turns it back on |
| `--no-docker` | no rootless Docker for the runner (no Docker packages, no daemon) |
| `--runner-root DIR` | where the runner's home, the agents' workspaces, caches and temp files are (default `/var/lib/agentkit-runner`). With `--update` it moves them, see [Moving the workspaces](#moving-the-workspaces-to-another-disk) |
| `--docker-data-dir DIR` | where the runner's Docker keeps images, containers and volumes (default: Docker's, `<runner-root>/.local/share/docker`). Use it to move them to a larger disk. Created owned by `agentkit-runner`, 0710; an existing non-empty directory of another user is refused |
| `--runner-memory SIZE` | memory limit for everything the runner starts, containers included (systemd `MemoryMax` on its user slice): `75%` (default), `8G`, `infinity` |
| `--yes`, `-y` | no confirmation prompt. Required when stdin is not a terminal (the script refuses otherwise) |
| `--no-install-deps` | check only: fail with the list of what is missing, install nothing |
| `--print-deps` | print the install plan and exit 0. No root needed, changes nothing (as non-root on apt, the distro's ansible-core version may be unknown; the install run checks again) |
| `--docker`, `--no-install-claude` | the opposites of `--no-docker` and `--install-claude`, to override a saved value with `--update` |
| `--prefix`, `--bin-dir`, `--etc-dir`, `--state-dir`, `--deploy-home`, `--print-layout` | where things go, see [Locations](#locations-layout-options) |

Re-running is safe: it skips steps that are already done, refreshes the venv and keeps a `token_file:` line
you added by hand. The options are saved in `<etc-dir>/install.conf`, so an existing install is updated with
`sudo ./install.sh --update`, see [Updating](#updating).

### What it does

| Step | Result |
|---|---|
| prerequisites | missing tools installed after confirmation, see [How prerequisites are installed](#how-prerequisites-are-installed) |
| server preparation | the orchestrator user, its closed home and the sudoers includedir line, see [Server preparation](#server-preparation-done-by---system) |
| venv | `/opt/agentkit`, built with `uv venv` + `uv pip install <kit>` (not editable), `chown -R root:root`, `chmod -R go-w` |
| entry points | `agentctl agentkit-orchestrate agentkit-validate agentkit-deploy agentkit-infra-check agentkit-summary agentkit-statusline agentkit-guard agentkit-askpass agentkit-runner-exec`, symlinked into `/usr/local/bin` |
| layout | `<etc-dir>/layout.yaml` (`root:root 0644`) and the generated module `agentkit/_layout.py` inside the root-owned venv, see [Locations](#locations-layout-options) |
| deploy user | system user `deploy` (home from `useradd`'s default home base, usually `/home/deploy`, or `--deploy-home`; 0700), created if missing |
| runner user | system user `agentkit-runner` (home and runner root `/var/lib/agentkit-runner`, 0750, shell `/bin/bash` so `claude` can log in), created if missing. Must not be in the orchestrator's group or in sudo/wheel/adm/docker. ACL `u:<orchestrator>:--x` on its home so the orchestrator can reach the outbox |
| rootless Docker | see [Rootless Docker for the runner](#rootless-docker-for-the-runner) (skipped with `--no-docker`, and with a warning on hosts without systemd) |
| `/etc/agentkit/runner.yaml` | `root:root 0644`: `runner_user`, `runner_root`, `exchange_root` and `env_file:` (the runner's env file with `DOCKER_HOST`; an `env_file:` line you added is kept on re-runs). Its presence switches the orchestrator to the sudo transport |
| `/var/lib/agentkit/exchange/` | owned by the orchestrator user, 0755: the git bundles it hands to the runner |
| `/etc/agentkit/install.conf` | `root:root 0644`: the options of this run and the kit commit, reused by [`--update`](#updating) |
| `/etc/agentkit/projects/myapp.conf` | `root:root 0644`, one per project, named after its directory: `project`, `remote_url`, `admin_remote_url`, `deploy` |
| `/etc/agentkit/deploy.d/myapp.yaml` | `root:root 0644`, with `project_root: /srv/myapp`, `remote_url: <--remote-url>` and `state_dir: /var/lib/agentkit/myapp` (only with `--project`; `--remote-url` is then required) |
| `/etc/sudoers.d/agentkit` | `root:root 0440`, checked with `visudo -cf` before it is installed (the rules are in [Security model](security.md#security-model)) |
| project protection | `chmod o-rwx <project>`; any ACL entry for `agentkit-runner` is removed; the script fails if the runner user can still enter the project |
| `/var/lib/agentkit/myapp/` | the deploy state dir, owned by `deploy`, 0755: deploy records, deploy logs, the bare git mirror `mirror.git` and the staged artifact copies `artifacts/<version>/` |
| read access for `deploy` | `setfacl -R -m u:deploy:rX` on the project (for `.agents/artifacts/` and `pipeline.db`), plus default ACLs on its directories so new files inherit the access. Parent directories get `u:deploy:--x` when needed. Without `setfacl`, the script prints the group-based alternative |
| git | no `safe.directory`: the deploy user never runs git in the project. A stale entry from older versions is removed |

### Rootless Docker for the runner

Tests that start containers need Docker as the user that runs them: `agentkit-runner`, which runs the
agents, the gate and the build. It gets its own **rootless** daemon. A daemon owned by root or by the
orchestrator would be a way out of the sandbox: whoever reaches a Docker socket can do what its owner can.
That is why neither user may be in the `docker` group. With a rootless daemon, a container reaches nothing
beyond the runner's own files.

| Step | Result |
|---|---|
| packages | if `dockerd-rootless-setuptool.sh` is missing: Docker's repository (apt: key checked against Docker's fingerprint, `/etc/apt/keyrings/docker.asc`; dnf: `/etc/yum.repos.d/docker-ce.repo`), then `docker-ce docker-ce-cli containerd.io docker-ce-rootless-extras`. The system daemon that these packages start is disabled again, because agent-kit does not use it. A daemon that was already there is left alone. A Docker not from Docker's repository, or a distribution without one (openSUSE, Arch), stops the install: install the rootless extras yourself, or pass `--no-docker` |
| subuid/subgid | a range of 65536 ids for `agentkit-runner`, above every existing range in `/etc/subuid` and `/etc/subgid` (kept if it has one) |
| memory | `/etc/systemd/system/user-<uid>.slice.d/agentkit.conf` with `MemoryMax=<--runner-memory>` |
| user session | `loginctl enable-linger agentkit-runner`: its user services run without a login |
| data | `--docker-data-dir` goes into `<runner-root>/.config/docker/daemon.json` as `data-root` (an existing file with another data-root is left alone, with a warning) |
| daemon | `dockerd-rootless-setuptool.sh install` as the runner. The socket is `/run/user/<uid>/docker.sock` |
| cleanup | user timer `agentkit-docker-prune.timer`, daily: stopped containers after 1 day, unused images and build cache after 7 days, unused anonymous volumes |
| env file | `DOCKER_HOST=unix:///run/user/<uid>/docker.sock` in the runner's env file: the one `runner.yaml` names, else `<runner-root>/runner.env` (runner-owned, 0600), which `runner.yaml` then names |
| check | `scripts/runner-docker-check.sh` (below); the install stops if it fails |

Check it at any time, from the agent-kit checkout:

```bash
sudo scripts/runner-docker-check.sh      # --etc-dir DIR for a non-default layout
```

It runs as the runner with its env file and checks `DOCKER_HOST`, a rootless daemon, a mounted project
folder, the socket passed into a container (what Testcontainers' Ryuk does) and a published port reached
from the host. It pulls `alpine` and `nginx:alpine`.

Before every gate and build, `agentkit-runner-exec` pings the daemon. If it does not answer, the task waits
in the gate instead of going back to the developer, and a `runner_unavailable` alert goes out (see
[Operations](operations.md#troubleshooting)).

### Server preparation done by `--system`

Runs right after the prerequisites (so `sudo` and `visudo` exist), before anything else is set up.

| Step | Result |
|---|---|
| orchestrator user | `--orchestrator-user` (default `orchestrator`). Created if missing with `useradd --create-home --shell /bin/bash` (a regular user: it owns the project and the crontab). The script **stops** if the user, new or existing, is in `sudo`/`wheel`/`adm`/`admin`/`docker` or has an unrestricted sudo rule (`(ALL) ALL`, `NOPASSWD: ALL`, as listed by `sudo -l -U`): use a dedicated non-admin user |
| its home | `chmod o-rwx` if other users can enter it (a new home ends up 0750), so the runner user (untrusted code) cannot read world-readable files in it. The deploy user still gets its own traverse ACL to the project |
| `/etc/sudoers` | if it lacks `@includedir /etc/sudoers.d` (or the older `#includedir`), the line is appended to a copy, the copy is checked with `visudo -cf`, and only then installed as `root:root 0440`. Nothing else in the file is touched; if `visudo` rejects the result, the script stops and `/etc/sudoers` is unchanged |

### How prerequisites are installed

Before anything else, `--system` checks what is missing (on sudo's `secure_path`: `<bin-dir>`, `/usr/bin`,
`/bin`), prints the plan (`will install: ...`) and asks for confirmation. It installs only what is missing,
so a second run prints `nothing to install`. It does not upgrade tools that are already present.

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

### Locations (layout options)

All system locations are options of `install.sh --system`. Paths must be absolute, without `..`, spaces or
glob characters. The tables in these docs use the defaults.

| Option | Default | Holds |
|---|---|---|
| `--prefix DIR` | `/opt/agentkit` | the root-owned venv (a managed Python, if needed, goes to `<prefix>-python`) |
| `--bin-dir DIR` | `/usr/local/bin` | the entry point symlinks; also the paths in the sudoers rules, sudo's `secure_path`, the deployer's command and the runner transport |
| `--etc-dir DIR` | `/etc/agentkit` | `layout.yaml`, `install.conf`, `projects/`, `deploy.d/`, `runner.yaml`, `agent.env` |
| `--state-dir DIR` | `/var/lib/agentkit` | the exchange dir (`exchange/`) and the deploy state dirs (`<project>/`) |
| `--runner-root DIR` | `/var/lib/agentkit-runner` | the runner user's home (Claude login, tool caches), the agents' workspaces (`<project>/`) and their temp files (`.tmp/`). Its parent must be root-owned and not group/world-writable; the installer [sees to that](#moving-the-workspaces-to-another-disk) |
| `--deploy-home DIR` | `useradd` default | home of a newly created deploy user |

`./install.sh [options] --print-layout` prints the effective layout and exits (no root needed). Only
`--runner-root` can be moved (next section). For the others, re-running with other values moves nothing: the
script warns about the old locations (read from the previous `layout.yaml`) and leaves them for you to
remove. Use the same options on every re-run.

How the installed tools find the layout (`agentkit.syslayout`): `install.sh --system` writes the effective
layout as generated code (`agentkit/_layout.py`) into the root-owned venv, and the installed tools read it
from there only, never from environment variables, the cwd or a user-writable file. Without that module
(an older install), a process under sudo, as root or from a root-owned package reads only
`/etc/agentkit/layout.yaml`, and only if it is root-owned and not group/world-writable; otherwise the
defaults apply. Only in development (not under sudo, not root, not a root-owned package) may
`AGENTKIT_LAYOUT_FILE` point at another layout file (tests use this).

### Moving the workspaces to another disk

The runner root grows with every project: clones, build output, dependency caches and whatever the agents
download. To move it off the system disk:

```bash
sudo ./install.sh --update --runner-root /mnt/data/agentkit --dry-run   # checks and shows sizes
sudo ./install.sh --update --runner-root /mnt/data/agentkit
```

The interactive upgrade does the same when you change `runner_root` in its list of options.

- **Choose** a directory that doesn't exist yet or is empty, not a mount point itself. The file system must support Unix permissions and ACLs and not be mounted `noexec`.
- **Ownership is set for you.** Only root may be able to replace the runner root, so its parent must belong to
  root. A missing parent is created that way, and one that holds nothing else is given to root (0755). A parent
  with other files that isn't root's, such as the top of your data disk, is left alone: the directory you
  named becomes root's and the runner root is `runner/` in it, here `/mnt/data/agentkit/runner`. `--dry-run`
  shows the final path.
- **What happens:** the pipelines are paused and backed up as in every update. The runner's Docker and other
  services stop, everything is copied (or renamed on the same file system), the runner's home and
  `runner.yaml` are changed, the old copy is deleted, and Docker starts again. The Claude login and the caches move along.
- **The old path becomes a link** to the new one, because files in the runner's home hold absolute paths. Keep it.
- **It stops before changing anything** if there is not enough space, or if the runner still has processes
  after its services stopped (such as an open `sudo -u agentkit-runner -i claude`). If the move is
  interrupted, run the same command again: it goes on where it stopped.
- **Docker images** move along only if they are in the runner's home, which is the default. With
  `--docker-data-dir` they stay where they are.

**Temp files:** every agent, gate and build run gets its own `TMPDIR` in `<runner-root>/.tmp/`, removed when the
run ends (leftovers of killed runs after 2 days). A `TMPDIR=` line in the runner's env file replaces it. Java
ignores `TMPDIR`; if your builds fill `/tmp`, add `JAVA_TOOL_OPTIONS=-Djava.io.tmpdir=<dir>` to the env file.

## Credentials (after the system part)

**Deploy user** (SSH key for the target hosts and the vault password):

```bash
sudo -iu deploy
install -d -m 0700 ~/.ssh && ssh-keygen -t ed25519 -f ~/.ssh/id_ed25519 -N ''   # add .pub to the servers
printf '%s\n' "$(openssl rand -base64 32)" > ~/.vault-pass && chmod 0600 ~/.vault-pass
```

Set `deploy.vault_password_file: /home/deploy/.vault-pass` in the profile.

The deploy user also needs **read access to the remote** (`remote_url`), because it keeps its own mirror:

- SSH remote (recommended): add a read-only deploy key (`~/.ssh/id_ed25519.pub` of `deploy`, or a
  separate key) to the GitLab project or GitHub repository and accept the host key once
  (`sudo -iu deploy ssh -T git@gitlab.example.com`, or `git@github.com`).
- HTTPS remote: put a read-only token (GitLab: `read_repository`; GitHub: fine-grained with Contents
  read) in a file owned by `deploy` (mode 0600) and add
  `token_file: /home/deploy/.gitlab-read-token` to `/etc/agentkit/deploy.d/<project>.yaml`. `agentkit-deploy` reads
  it and hands it to git through `agentkit-askpass`.

**Runner user** (it runs every agent; Claude Code needs its own login, once):

```bash
sudo -u agentkit-runner -i claude          # log in with your subscription, then /exit
```

`sudo` resets the environment (`env_reset`), so an `ANTHROPIC_API_KEY` in the orchestrator's environment
never reaches the agents. API-key users put the key in the runner's env file, which only the runner user can
read. With rootless Docker, `runner.yaml` already names it (`/var/lib/agentkit-runner/runner.env`):

```bash
sudo -u agentkit-runner sh -c 'echo ANTHROPIC_API_KEY=sk-ant-... >> /var/lib/agentkit-runner/runner.env'
```

With `--no-docker` there is none yet: create it and point `runner.yaml` at it:

```bash
sudo -u agentkit-runner install -m 0600 /dev/null /var/lib/agentkit-runner/runner.env
sudo -u agentkit-runner sh -c 'echo ANTHROPIC_API_KEY=sk-ant-... >> /var/lib/agentkit-runner/runner.env'
echo 'env_file: /var/lib/agentkit-runner/runner.env' | sudo tee -a /etc/agentkit/runner.yaml
```

`agentkit-runner-exec` refuses an `env_file` that is a symlink, not owned by the runner user, or not 0600.
The project's toolchain (JDK, Node, uv, ...) must also be usable by `agentkit-runner`: the gate, the build
and `agentkit-infra-check` run as it.

## Project part (as the orchestrator OS user)

```bash
cd /opt/src/agent-kit
./install.sh /srv/myapp            # --update-files: refresh the kit's files; --force: overwrite all
```

| Source | Target |
|---|---|
| `agents/*.md` | `.claude/agents/` |
| `skills/configure-project/`, `skills/plan-backlog/` | `.claude/skills/` |
| `settings/settings.json` | merged into `.claude/settings.json` with `jq`: objects deep-merged, arrays unioned without duplicates, your scalar values kept (the kit's win only with `--force`) |
| `templates/profile.yaml`, `templates/domain.md`, `templates/product.md` | `.agents/` |
| `templates/backlog/{README.md,task.md}` | `backlog/` |
| `templates/design/README.md` | `design/README.md` (shared design rules; see [Design material](configure.md#design-material)) |
| `templates/` (without `ansible/`) | `.agents/kit/templates/` (spec templates the agents read) |
| `templates/ansible/` | `.agents/kit/ansible/` (reference roles for the infra agent) |
| — | `specs/`, `.agents/{logs,state,work,reports,artifacts}/` |
| — | `.gitignore` gets `.agents/logs/ .agents/state/ .agents/work/ .agents/reports/ .agents/artifacts/ .agents/deploy-results/ .agents/exchange/ .agents/runner/ .agents/code/` (`exchange/` and `runner/` are used only without `runner.yaml`, `code/` only in [admin repo mode](#admin-repo-mode)) |
| — | `agentctl db init` (SQLite schema) |

Existing files are never overwritten unless you pass `--force` (everything) or `--update-files` (only the
kit's own files, see [Updating](#updating)), and re-running the script changes nothing. Commit `.claude/`, `.agents/profile.yaml`, `.agents/domain.md`, `.agents/product.md`,
`.agents/kit/`, `backlog/`, `design/` and `specs/`. The agents read `.agents/kit/` from their clones, so it must be in git.

Next step: **run `claude`, then `/configure-project`.**

## Admin repo mode

By default agent-kit's files (the kit, the profile, the backlog, design material and every task's spec files)
live in the project's own repository. In admin repo mode they live in a separate **admin repo**, and the
project's repository (the **code repo**) only ever gets code: the agents' branches and MRs hold nothing of
agent-kit. Use it when the code repo is shared with people who don't use agent-kit, or when you don't want
its history to carry the backlog.

```bash
cd /opt/src/agent-kit
./install.sh --admin-repo --code-url git@gitlab.com:me/app.git ~/projects/app-admin    # as the orchestrator
sudo ./install.sh --system --yes --no-deploy --project /home/orchestrator/projects/app-admin
```

If agent-kit already runs another project on this machine, replace the second command with
[`--add-project`](#adding-another-project).

With deploy, the system part names both repositories: the deploy user mirrors the code repo (tags,
playbooks, vault files) and the admin repo (the profile and the production approvals). A local hub is a path;
`install.sh` gives the deploy user read access to it. For a remote admin repo, give the deploy user a
read-only key or token for it, as for the code repo.

```bash
sudo ./install.sh --system --yes --project /home/orchestrator/projects/app-admin \
  --remote-url git@gitlab.com:me/app.git --admin-remote-url /home/orchestrator/projects/app-admin.git
```

| Path | What it is |
|---|---|
| `~/projects/app-admin.git` | the **hub**: a bare repo on this machine, the shared copy of the admin repo (with `--admin-url <git URL>` an existing remote takes its place) |
| `~/projects/app-admin/` | the orchestrator's checkout of the hub: the project root (`agentctl --project`, cron) |
| `~/projects/app-admin/.agents/code/` | the orchestrator's clone of the code repo (gitignored), cloned on its first run; branches, the gate and MRs work on it |

The profile names the code repo; `forge:` describes the code repo too (MRs, statuses, the token):

```yaml
admin_repo:
  code_remote_url: git@gitlab.com:me/app.git
  default_branch: main      # the admin repo's; project.repo_default_branch is the code repo's
```

**How it works.** Every agent works in a clone of the code repo, with a read-only snapshot of the admin repo
next to the code as `.agentkit/` (never committed; git ignores it there). The kit's agents and settings come
from that snapshot, and the code repo's own `CLAUDE.md` and `.claude/settings.json` still apply. What an
agent writes under `.agentkit/specs/<task>/` is committed to the admin repo by the orchestrator, straight to
its default branch. When an MR is merged, the orchestrator sets the task's `status: done` in the admin repo.
The MR names the backlog file and the design material by their admin repo paths; QA's screenshots are
uploaded to it on GitLab and named on GitHub.

**Releases and deploy.** The release notes and the deploy reports are written into the admin repo's
snapshot too. Tags, the playbooks and the vault files stay in the code repo (`agentctl release tag` and
`agentctl secrets` work on the code clone). `agentctl approve-production` commits the approval to the admin
repo, and agentkit-deploy reads the profile and the approvals only from its mirror of the admin repo. Because
the agents commit specs to the admin repo, agentkit-deploy uses its profile only if every commit that ever
touched `.agents/profile.yaml` is a human's on the default branch's first-parent chain: change the profile
with direct commits on the default branch, or squash merges.

**Editing the backlog.** Clone the hub (`git clone ~orchestrator/projects/app-admin.git`, or the remote), edit,
commit and push, exactly as you would in the code repo; or use `agentctl new/promote/drop` as the
orchestrator. Run `/configure-project` and `/plan-backlog` in a clone of the hub (they read the code from
`.agents/code/`, or from a checkout you point them to).

**A local hub can be lost.** With no remote, the hub on this machine is the only copy of the backlog and the
specs. `install.sh --update` puts a bundle of it into its backup (`admin-hub.bundle`); for more, push it to a
remote of your own (`git -C ~/projects/app-admin remote set-url origin <url>` after pushing the hub there, and
with deploy `sudo ./install.sh --update --admin-remote-url <url>`), or back it up with the server.

## Adding another project

One install runs any number of projects. Each has its own checkout, pipeline state, locks, runner clones,
backlog and deploy config, and its own crontab lines. A project's **name** is its directory's name, so the
directories need different names (letters, digits, `.`, `_`, `-`; not `exchange`).

```bash
# 1. As the orchestrator user: clone the project, or create an admin repo, and run the project part.
/opt/src/agent-kit/install.sh ~/projects/second
# 2. As root: register it. Deploy is on by default and needs --remote-url (and --admin-remote-url in admin
#    repo mode); --no-deploy leaves it off.
sudo /opt/src/agent-kit/install.sh --add-project /home/orchestrator/projects/second --no-deploy
```

Then configure it like the first one (`/configure-project`, credentials) and add its
[crontab lines](operations.md#several-projects).

Or run `sudo ./install.sh` and choose the install questions: they clone and register the new project in one go
and leave the other projects' settings alone.

`--add-project` changes nothing of the other projects or of the install's own options, and doesn't reinstall
the kit: the checkout must be the installed version (otherwise run `--update` first). Don't use `--system`
for this: it resets every option of the install that you don't repeat.

- **Change a project's options:** `sudo ./install.sh --update --project <path>` with `--remote-url`,
  `--admin-remote-url`, `--deploy` or `--no-deploy`. This also updates the kit.
- **Remove a project:** `sudo ./install.sh --remove-project <name>`. It forgets the project and turns its
  deploy off, deletes none of its files and lists what is left. Remove its crontab lines yourself.
- **Shared by all projects:** the OS users, the Claude login, the runner's memory limit and Docker daemon, and
  `agent.env`. What that means for projects that deploy is in the [Security model](security.md).

## Updating

Editing or pulling the kit checkout changes nothing by itself: the other users run the root-owned copy in
`/opt/agentkit`, and every project has its own copies of the agents, skills and templates. One command
updates both, for every project, with the options of the last install:

```bash
git -C /opt/src/agent-kit pull --ff-only
sudo /opt/src/agent-kit/install.sh --update                # --dry-run first to see the plan
```

**Interactive upgrade:** `sudo ./install.sh` and choose Upgrade. It does the same, explains each step, and also:

- fetches the kit, lists the new commits and offers a fast-forward pull (as the owner of the checkout), then
  continues with the new installer;
- lists the saved options, the install's and each project's, and lets you change them; of the locations, only
  the runner root ([it is moved](#moving-the-workspaces-to-another-disk));
- offers to commit the changed project files and push them to the default branch, and resumes the pipeline if
  validation passed and it was not paused before. It offers this only if the project was clean, on its default
  branch and level with the remote before the update, and the orchestrator user can reach the remote without a
  password. Otherwise it says why, and you finish by hand as below.

`--update` installs the checkout as it is (it refuses uncommitted changes unless you pass `--allow-dirty`), shows
the plan with every option and where its value comes from (`saved`, `derived`, `override` or `default`) and
the commits since the last install, and asks for confirmation (`--yes` skips it). Then:

| Step | What happens |
|---|---|
| pause | in every project, `.agents/state/paused` is created (by the orchestrator user), and the update waits for a running orchestrator, build or deploy to finish: up to 30 minutes, `--wait 2h` for longer. It holds the pipeline's locks until it ends |
| backup | `~<orchestrator>/agentkit-backups/<project>-<UTC time>/` (orchestrator-owned, 0700): `state/` (the database copied with SQLite's backup API), `project-files.tar.gz` (`.claude/agents`, `.claude/skills`, `.claude/settings.json`, `.agents/kit`), in [admin repo mode](#admin-repo-mode) with a local hub `admin-hub.bundle` (all of it), the old `install.conf` and the project's `project.conf`, and `kit.txt` with the old and new kit commits. Old backups are not removed: delete them yourself |
| move | only with a new `--runner-root`: [the workspaces move](#moving-the-workspaces-to-another-disk) |
| system part | `install.sh --system` with the saved options (see below) |
| project files | `install.sh --update-files <project>` as the orchestrator user: the kit's own files (agents, skills, `.agents/kit/`) are replaced, missing files are added, `settings.json` is merged keeping your values. Your profile, domain, product, backlog and design notes are never touched. Files the kit no longer ships are reported, not deleted. Nothing is committed |
| validate | `agentkit-validate`; if the profile template changed, a hint to compare your profile with it |
| resume | only when nothing needs you: the pipeline was not paused before, validation passed and no project file changed |

When project files changed, the pipeline stays paused, because the runner only sees what is pushed to the
default branch. Finish as the orchestrator user:

```bash
cd /home/orchestrator/projects/myapp
git status --short && git diff                     # review the updated kit files
git add -A && git commit -m "Update agent-kit" && git push
agentctl unpause
```

Each project resumes on its own: one that needs you doesn't hold back the others.

If a step fails, the pipelines stay paused and the message names the step, the projects and their backups. Fix the cause
and run `--update` again: it takes over its own pause.

**Saved options.** Every `--system` run writes `<etc-dir>/install.conf` (`root:root 0644`, `key=value`) with
the options it ran with and the kit commit; the layout comes from `<etc-dir>/layout.yaml`. `--update` reads
both. Each project's own options (`--project`, `--remote-url`, `--admin-remote-url`, `--[no-]deploy`) are in
`<etc-dir>/projects/<name>.conf`; to change one with several projects, name the project with `--project`. Any
`--system` option given to `--update` replaces the saved value and is saved for the next update,
e.g. `sudo ./install.sh --update --runner-memory 8G`. To undo a saved flag, use the opposite option:
`--docker` / `--no-docker`, `--install-claude` / `--no-install-claude`, `--extra-packages ""`. With a
non-default etc dir, pass `--etc-dir` so the saved options are found.

**Installs from before `install.conf`:** the first `--update` derives the options from what the install left
behind (`deploy.yaml`, `/etc/sudoers.d/agentkit`, the runner's `daemon.json` and memory limit) and marks them
`derived` in the plan. Check them, and pass anything that is missing or wrong, such as `--extra-packages` or
`--install-claude`, which cannot be derived.

**Installs from before `projects/`** (one project per install): the first `--update` or `--system` moves the
project's options from `install.conf` to `projects/<name>.conf` and `deploy.yaml` to `deploy.d/<name>.yaml`,
with its `token_file` line. The old file stays as `deploy.yaml.migrated`. The deployer agent's commands
changed too: commit and push the updated kit files before you unpause.

**Not updated by this:** tools that are already installed, i.e. `uv`, `ansible` and `ansible-lint` (see
[Bumping pinned tool versions](development.md#bumping-pinned-tool-versions)) and Claude Code
(`sudo -u agentkit-runner -i claude update`).

**Rollback:** check out the old commit from the backup's `kit.txt` in the kit checkout and run
`--update` again. Then, as the orchestrator user with the pipeline paused, copy the backup's `state/` over
`.agents/state/` if the update migrated the database (work done since the backup is then missing from it),
and unpack `project-files.tar.gz` into the project (or `git checkout` the old kit files).
A kit from before `projects/` knows only one project and doesn't find it by itself: rename
`deploy.yaml.migrated` back to `deploy.yaml` and pass `--project` and `--remote-url` (and `--admin-remote-url`
if you use it).

### Manual update

Without `--update`, the same steps by hand. The examples use the paths from the quickstart.

1. **Pause and wait for a running orchestrator (orchestrator user).** `agentctl pause` only stops new runs;
   `flock` returns once the current one has finished. Then back up the database: schema migrations run
   automatically with the new version and cannot be undone.
   ```bash
   cd /home/orchestrator/projects/myapp
   agentctl pause
   flock .agents/state/lock true
   cp -a .agents/state ~/myapp-state-$(date +%F)
   ```
2. **Update the checkout and the system part (root).** Use the **same options as before**, including the
   layout options, `--orchestrator-user` and `--deploy-user` (they are in `<etc-dir>/install.conf` and `<etc-dir>/projects/`).
   ```bash
   sudo git -C /opt/src/agent-kit rev-parse HEAD      # note it for a rollback
   sudo git -C /opt/src/agent-kit pull --ff-only
   sudo /opt/src/agent-kit/install.sh --system --yes --deploy-user deploy \
     --project /home/orchestrator/projects/myapp --remote-url <git URL the deploy user can read>
   ```
3. **Update the project files (orchestrator user).** `--update-files` replaces the kit's own files (agents,
   skills, `.agents/kit/`) and keeps yours (profile, domain, product, backlog and design notes, your values
   in `.claude/settings.json`). `--force` would replace those too.
   ```bash
   cd /home/orchestrator/projects/myapp
   git pull --ff-only && git status --short           # start from a clean default branch
   /opt/src/agent-kit/install.sh --update-files "$PWD"
   git diff                                           # review; re-apply your own changes to kit files
   ```
4. **Check, push and resume (orchestrator user).** Compare your profile with the new template for added or
   renamed keys (unknown keys are rejected), then commit and push the files to the default branch: the
   runner only sees what is on it.
   ```bash
   git diff --no-index .agents/profile.yaml .agents/kit/templates/profile.yaml
   agentkit-validate
   agentkit-orchestrate --dry-run                     # with agent.env loaded, as in the crontab
   agentctl unpause
   ```

**From a version before `--orchestrator-user` defaulted to `orchestrator`:** earlier versions used
`$SUDO_USER`. Pass `--orchestrator-user` with the user you used before, otherwise a new `orchestrator` user is
created and the sudo rule moves to it.

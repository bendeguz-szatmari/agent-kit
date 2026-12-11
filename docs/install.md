# Install

## Prerequisites

On the machine that runs the agents (a VM or devcontainer, see [Security model](security.md)), a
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

Installation has two parts.

## System part (root, once per server)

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
| `/etc/sudoers.d/agentkit` | `root:root 0440`, checked with `visudo -cf` before it is installed (the rules are in [Security model](security.md#security-model)) |
| project protection | `chmod o-rwx <project>`; any ACL entry for `agentkit-runner` is removed; the script fails if the runner user can still enter the project |
| `/var/lib/agentkit/myapp/` | the deploy state dir, owned by `deploy`, 0755: deploy records, deploy logs, the bare git mirror `mirror.git` and the staged artifact copies `artifacts/<version>/` |
| read access for `deploy` | `setfacl -R -m u:deploy:rX` on the project (for `.agents/artifacts/` and `pipeline.db`), plus default ACLs on its directories so new files inherit the access. Parent directories get `u:deploy:--x` when needed. Without `setfacl`, the script prints the group-based alternative |
| git | no `safe.directory`: the deploy user never runs git in the project. A stale entry from older versions is removed |

### Server preparation done by `--system`

Runs right after the prerequisites (so `sudo` and `visudo` exist), before anything else is set up.

| Step | Result |
|---|---|
| orchestrator user | `--orchestrator-user` (default `orchestrator`). Created if missing with `useradd --create-home --shell /bin/bash` (a regular user: it owns the project and the crontab). The script **stops** if the user, new or existing, is in `sudo`/`wheel`/`adm`/`admin`/`docker` or has an unrestricted sudo rule (`(ALL) ALL`, `NOPASSWD: ALL`, as listed by `sudo -l -U`): use a dedicated non-admin user |
| its home | `chmod o-rwx` if other users can enter it (a new home ends up 0750), so the runner user (untrusted code) cannot read world-readable files in it. The deploy user still gets its own traverse ACL to the project |
| `/etc/sudoers` | if it lacks `@includedir /etc/sudoers.d` (or the older `#includedir`), the line is appended to a copy, the copy is checked with `visudo -cf`, and only then installed as `root:root 0440`. Nothing else in the file is touched; if `visudo` rejects the result, the script stops and `/etc/sudoers` is unchanged |

### Prerequisites installed by `--system`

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

### Locations (layout options)

All system locations are options of `install.sh --system`. Paths must be absolute, without `..`, spaces or
glob characters. The tables in these docs use the defaults.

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

### Supported platforms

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

## Project part (as the orchestrator OS user)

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

#!/usr/bin/env bash
# agent-kit installer.
#
#   sudo ./install.sh
#       Interactive install or upgrade (scripts/wizard.sh): asks for the options below, explains each step and
#       confirms once. Needs a terminal; every other form asks nothing beyond a confirmation.
#
#   sudo ./install.sh --system [--deploy-user deploy] [--orchestrator-user <user>]
#                         [--project <path> --remote-url <git-url> [--admin-remote-url <git-url>]] [layout options]
#       Root part, once per server: the orchestrator OS user (default "orchestrator"; created if missing,
#       home 0750, must not be an admin), the '@includedir /etc/sudoers.d' line in /etc/sudoers (added and
#       checked with visudo if missing), root-owned venv in <prefix>, entry points in <bin-dir>,
#       the runner OS user agentkit-runner (runs every agent and all repo code; holds no secrets),
#       <etc-dir>/runner.yaml, the deploy OS user, <etc-dir>/deploy.yaml, /etc/sudoers.d/agentkit,
#       the exchange dir, the deploy-owned state dir (<state-dir>/<project>), read access to the
#       project for the deploy user, and no access at all to the project for the runner user.
#       The effective layout is written to <etc-dir>/layout.yaml and, as generated code, into the
#       installed package (agentkit/_layout.py), which is where the installed tools read it from.
#
#       Missing prerequisites (git, jq, sudo, acl, curl, python3, ansible-core, ansible-lint, uv, Docker with
#       its rootless extras, ...) are installed first, after confirmation (scripts/deps.sh; --yes,
#       --no-install-deps, --install-claude, --extra-packages, --no-docker).
#
#   sudo ./install.sh --update [--dry-run] [--yes] [--allow-dirty] [--wait 30m] [any --system option]
#       Update an existing install from this checkout with the options saved in <etc-dir>/install.conf
#       (options given here replace them): pause the pipeline, back up its state and the kit's project
#       files, run the system part, replace the kit's project files (uncommitted), validate, resume.
#       With a new --runner-root it also moves the runner's home and workspaces there (scripts/runner-move.sh).
#
#   ./install.sh [layout options] --print-layout
#       Print the effective layout and exit (no root needed, changes nothing).
#
#   ./install.sh [layout options] [--install-claude] [--extra-packages "..."] --print-deps
#       Print what --system would install and exit (no root needed, changes nothing).
#
#   ./install.sh [--force | --update-files] <project-path>
#       Project part, as the orchestrator OS user: agents, skills, settings merge, profile/domain/product templates,
#       backlog/specs skeleton, .gitignore entries, SQLite init. Never overwrites existing files
#       unless --force. --update-files replaces only the kit's own files (agents, skills, .agents/kit) and
#       keeps the user's (profile, domain, product, backlog and design notes, settings values).
#
# Both parts are idempotent.
set -euo pipefail
# With pipefail, never `cmd | grep -q`: grep stops at the first match, cmd dies of SIGPIPE and the match counts as
# a failure. Use `grep -q ... < <(cmd)`, also in the sourced scripts (shellcheck can't see pipefail there).

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly KIT_DIR
# Layout defaults: keep in sync with agentkit.syslayout.SystemLayout.
readonly DEFAULT_PREFIX="/opt/agentkit"
readonly DEFAULT_BIN_DIR="/usr/local/bin"
readonly DEFAULT_ETC_DIR="/etc/agentkit"
readonly DEFAULT_STATE_DIR="/var/lib/agentkit"
readonly DEFAULT_RUNNER_ROOT="/var/lib/agentkit-runner"
readonly LAYOUT_KEYS=(prefix bin_dir etc_dir state_dir runner_root)
readonly SUDOERS_FILE="/etc/sudoers.d/agentkit"
readonly MIN_PYTHON_MINOR=11
readonly RUNNER_USER="agentkit-runner"
readonly DEFAULT_ORCH_USER="orchestrator"
readonly ADMIN_GROUPS_RE='sudo|wheel|adm|admin|docker'
readonly ENTRY_POINTS=(
  agentctl agentkit-orchestrate agentkit-validate agentkit-deploy agentkit-infra-check
  agentkit-summary agentkit-statusline agentkit-guard agentkit-askpass agentkit-runner-exec
)
readonly GITIGNORE_ENTRIES=(
  .agents/logs/ .agents/state/ .agents/work/ .agents/reports/ .agents/artifacts/ .agents/deploy-results/
  .agents/exchange/ .agents/runner/ .agents/code/
)
readonly RUNTIME_DIRS=(logs state work reports artifacts)
# shellcheck source=scripts/deps.sh
source "$KIT_DIR/scripts/deps.sh"
# shellcheck source=scripts/runner-docker.sh
source "$KIT_DIR/scripts/runner-docker.sh"
# shellcheck source=scripts/update.sh
source "$KIT_DIR/scripts/update.sh"
# shellcheck source=scripts/runner-move.sh
source "$KIT_DIR/scripts/runner-move.sh"
# shellcheck source=scripts/projects.sh
source "$KIT_DIR/scripts/projects.sh"
# shellcheck source=scripts/wizard.sh
source "$KIT_DIR/scripts/wizard.sh"

FORCE=0
UPDATE=0
DRY_RUN=0
ALLOW_DIRTY=0
WAIT_SECONDS=1800
UPDATE_FILES=0
NEXT_STEPS=1
CHANGED_FILES=0
SYSTEM=0
ADD_PROJECT=0
REMOVE_PROJECT=""
PRINT_LAYOUT=0
PRINT_DEPS=0
ASSUME_YES=0
NO_INSTALL_DEPS=0
INSTALL_CLAUDE=0
RUNNER_DOCKER=1
DEPLOY=1
ADMIN_REPO=0
CODE_URL=""
ADMIN_URL=""
ADMIN_BRANCH="main"
DOCKER_DATA_DIR=""
RUNNER_MEMORY="75%"
EXTRA_PACKAGES=()
EXTRA_PACKAGES_FROM_ARGS=0
POSITIONAL_PROJECT=0
VENV_DIR="$DEFAULT_PREFIX"
BIN_DIR="$DEFAULT_BIN_DIR"
CONFIG_DIR="$DEFAULT_ETC_DIR"
STATE_ROOT="$DEFAULT_STATE_DIR"
RUNNER_ROOT="$DEFAULT_RUNNER_ROOT"
DEPLOY_HOME=""
DEPLOY_USER="deploy"
ORCH_USER="$DEFAULT_ORCH_USER"
PROJECT=""
REMOTE_URL=""
ADMIN_REMOTE_URL=""
STATE_DIR=""

log() { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage:
  sudo ./install.sh                    interactive install or upgrade, explains every step
  sudo ./install.sh --system [--deploy-user deploy] [--deploy-home DIR] [--orchestrator-user <user>]
                    [--project <path> --remote-url <git-url> [--admin-remote-url <git-url>]] [layout options]
  sudo ./install.sh --update [--dry-run] [--yes] [--allow-dirty] [--wait 30m] [--system options]
  sudo ./install.sh --add-project <path> (--remote-url <git-url> [--admin-remote-url <git-url>] | --no-deploy)
  sudo ./install.sh --remove-project <name>
  ./install.sh [--force | --update-files] <project-path>
  ./install.sh --admin-repo --code-url <git-url> [--admin-url <git-url>] <admin-dir>
  ./install.sh [layout options] --print-layout
  ./install.sh [layout options] [--install-claude] [--extra-packages "..."] --print-deps

  --orchestrator-user  the OS user that runs cron/agentctl and holds the GitLab or GitHub token and webhooks
                       (default: orchestrator; created if missing, must not be an admin).
                       --agent-user is a deprecated alias.
  --deploy-home DIR    home of a newly created deploy user (default: useradd's home base)

Prerequisites (--system installs what is missing, after printing the plan):
  --yes, -y            do not ask for confirmation (required when stdin is not a terminal)
  --no-install-deps    only check; fail listing what is missing
  --print-deps         print what would be installed and exit (no root needed, changes nothing)
  --install-claude     install Claude Code for agentkit-runner (official installer, run as that user)
  --no-install-claude  the opposite (default; overrides a saved --install-claude with --update)
  --extra-packages "a b"  extra distro packages, e.g. the project's toolchain ("" for none)

Admin repo mode (project part; agent-kit's files in a separate repo, the code repo gets only code):
  --admin-repo         create <admin-dir> as a checkout of a new local hub <admin-dir>.git (or of
                       --admin-url) holding the kit, profile, backlog, design and specs
  --code-url URL       the code repository the agents work on (cloned into <admin-dir>/.agents/code)
  --admin-url URL      use this (empty or existing) remote as the admin hub instead of a local one

Update (--update; the options of the last --system run are saved in <etc-dir>/install.conf):
  --dry-run            show the plan (options and where they come from, commits) and exit
  --allow-dirty        install a kit checkout with uncommitted changes
  --wait DURATION      how long to wait for a running orchestrator, build or deploy (default 30m)
  Any --system option replaces its saved value; pass --etc-dir for a non-default etc dir.
  It updates every project. --remote-url, --admin-remote-url and --[no-]deploy change one project: name it
  with --project <path> when there are several.

Several projects (the first comes with --system --project; each keeps its own options):
  --add-project PATH   set up one more project on this install; the others and the options of the install
                       stay as they are. The project's name is its directory's name
  --remove-project NAME  forget a project and turn its deploy off; deletes none of its files

Deploy (on by default):
  --no-deploy          no deploy config, deploy state dir or (without another project that deploys)
                       deploy user and sudo rule; the profile then has no build/deploy sections and tasks end at the merged MR (--remote-url optional)
  --deploy             the opposite (default; overrides a saved --no-deploy with --update)
  --admin-remote-url URL  admin repo mode: the admin repo (remote or local hub path) the deploy user also
                       mirrors; the profile and production approvals come from it (--remote-url names
                       the code repo)

Rootless Docker for agentkit-runner (on by default; needs systemd):
  --no-docker          skip it (by default Docker comes from Docker's repository when missing)
  --docker             the opposite (default; overrides a saved --no-docker with --update)
  --docker-data-dir DIR  images, containers and volumes (default: Docker's, in the runner's home)
  --runner-memory SIZE memory limit for the runner and its containers, systemd MemoryMax
                       (default 75%; e.g. 8G, 50%, infinity)

Layout options (absolute paths without spaces or glob characters):
  --prefix DIR         root-owned venv                     (default /opt/agentkit)
  --bin-dir DIR        entry point symlinks, sudoers paths (default /usr/local/bin)
  --etc-dir DIR        install.conf, projects/, deploy.d/, runner.yaml, layout.yaml, agent.env (default /etc/agentkit)
  --state-dir DIR      deploy state dirs and the exchange  (default /var/lib/agentkit)
  --runner-root DIR    runner user's home, workspaces and temp files (default /var/lib/agentkit-runner);
                       with --update, a new DIR moves them there, e.g. to a larger disk
  --print-layout       print the effective layout and exit
EOF
}

parse_args() {
  while (($# > 0)); do
    case "$1" in
      --system) SYSTEM=1 ;;
      --force) FORCE=1 ;;
      --update-files) UPDATE_FILES=1 ;;
      --no-next-steps) NEXT_STEPS=0 ;; # internal: the interactive install prints its own checklist
      --update) UPDATE=1 ;;
      --dry-run) DRY_RUN=1 ;;
      --allow-dirty) ALLOW_DIRTY=1 ;;
      --wait)
        WAIT_SECONDS="$(parse_duration "${2:?--wait needs a value}")" || die "invalid --wait: '$2' (e.g. 90s, 30m, 2h)"
        shift ;;
      --deploy-user) DEPLOY_USER="${2:?--deploy-user needs a value}"; shift ;;
      --orchestrator-user) ORCH_USER="${2:?--orchestrator-user needs a value}"; shift ;;
      --agent-user)
        warn "--agent-user is deprecated; use --orchestrator-user (agents now run as $RUNNER_USER)"
        ORCH_USER="${2:?--agent-user needs a value}"; shift ;;
      --project) PROJECT="${2:?--project needs a value}"; shift ;;
      --add-project) ADD_PROJECT=1; PROJECT="${2:?--add-project needs a path}"; shift ;;
      --remove-project) REMOVE_PROJECT="${2:?--remove-project needs a name}"; shift ;;
      --prefix) VENV_DIR="${2:?--prefix needs a value}"; shift ;;
      --bin-dir) BIN_DIR="${2:?--bin-dir needs a value}"; shift ;;
      --etc-dir) CONFIG_DIR="${2:?--etc-dir needs a value}"; shift ;;
      --state-dir) STATE_ROOT="${2:?--state-dir needs a value}"; shift ;;
      --runner-root) RUNNER_ROOT="${2:?--runner-root needs a value}"; shift ;;
      --deploy-home) DEPLOY_HOME="${2:?--deploy-home needs a value}"; shift ;;
      --print-layout) PRINT_LAYOUT=1 ;;
      --print-deps) PRINT_DEPS=1 ;;
      -y | --yes) ASSUME_YES=1 ;;
      --no-install-deps) NO_INSTALL_DEPS=1 ;;
      --install-claude) INSTALL_CLAUDE=1 ;;
      --no-install-claude) INSTALL_CLAUDE=0 ;;
      --docker) RUNNER_DOCKER=1 ;;
      --no-deploy) DEPLOY=0 ;;
      --deploy) DEPLOY=1 ;;
      --no-docker) RUNNER_DOCKER=0 ;;
      --docker-data-dir) DOCKER_DATA_DIR="${2:?--docker-data-dir needs a value}"; shift ;;
      --runner-memory) RUNNER_MEMORY="${2:?--runner-memory needs a value}"; shift ;;
      --extra-packages) parse_extra_packages "${2?--extra-packages needs a value}"; shift ;;
      --remote-url) REMOTE_URL="${2:?--remote-url needs a value}"; shift ;;
      --admin-remote-url) ADMIN_REMOTE_URL="${2:?--admin-remote-url needs a value}"; shift ;;
      --admin-repo) ADMIN_REPO=1 ;;
      --code-url) CODE_URL="${2:?--code-url needs a value}"; shift ;;
      --admin-url) ADMIN_URL="${2:?--admin-url needs a value}"; shift ;;
      -h | --help) usage; exit 0 ;;
      -*) usage >&2; die "unknown option: $1" ;;
      *)
        [[ "$POSITIONAL_PROJECT" -eq 0 && -z "$PROJECT" ]] || die "only one project path allowed"
        POSITIONAL_PROJECT=1
        PROJECT="$1" ;;
    esac
    shift
  done
}

# The first --extra-packages on the command line replaces the list (saved by an earlier install, see
# install.conf); further ones add to it. --extra-packages "" clears it.
parse_extra_packages() {
  local -a names
  local name
  if [[ "$EXTRA_PACKAGES_FROM_ARGS" -eq 0 ]]; then
    EXTRA_PACKAGES=()
    EXTRA_PACKAGES_FROM_ARGS=1
  fi
  read -r -a names <<<"$1"
  for name in "${names[@]}"; do
    valid_package_name "$name" || die "invalid package name in --extra-packages: '$name'"
    EXTRA_PACKAGES+=("$name")
  done
}

valid_user_name() { [[ "$1" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; }

# Same rule as agentkit.syslayout: absolute, no '..', no spaces, glob or shell characters, not "/".
valid_layout_path() {
  [[ "$1" =~ ^/[A-Za-z0-9._/+@:-]+$ && "$1" != "/" && "/$1/" != *"/../"* ]]
}

strip_trailing_slashes() {
  local path="$1"
  while [[ "$path" == */ && "$path" != "/" ]]; do path="${path%/}"; done
  printf '%s' "$path"
}

# Validate the layout options, then freeze every location derived from them.
finalize_layout() {
  local pair var value
  VENV_DIR="$(strip_trailing_slashes "$VENV_DIR")"
  BIN_DIR="$(strip_trailing_slashes "$BIN_DIR")"
  CONFIG_DIR="$(strip_trailing_slashes "$CONFIG_DIR")"
  STATE_ROOT="$(strip_trailing_slashes "$STATE_ROOT")"
  RUNNER_ROOT="$(strip_trailing_slashes "$RUNNER_ROOT")"
  for pair in --prefix:VENV_DIR --bin-dir:BIN_DIR --etc-dir:CONFIG_DIR --state-dir:STATE_ROOT \
    --runner-root:RUNNER_ROOT; do
    var="${pair#*:}"
    value="${!var}"
    valid_layout_path "$value" \
      || die "invalid ${pair%%:*}: '$value' (absolute path without '..', spaces or glob characters)"
  done
  choose_runner_root
  if [[ -n "$DOCKER_DATA_DIR" ]]; then
    DOCKER_DATA_DIR="$(strip_trailing_slashes "$DOCKER_DATA_DIR")"
    valid_layout_path "$DOCKER_DATA_DIR" || die "invalid --docker-data-dir: '$DOCKER_DATA_DIR'"
  fi
  valid_memory_limit "$RUNNER_MEMORY" || die "invalid --runner-memory: '$RUNNER_MEMORY' (e.g. 8G, 75%, infinity)"
  if [[ -n "$DEPLOY_HOME" ]]; then
    DEPLOY_HOME="$(strip_trailing_slashes "$DEPLOY_HOME")"
    valid_layout_path "$DEPLOY_HOME" || die "invalid --deploy-home: '$DEPLOY_HOME'"
  fi
  PYTHON_DIR="$VENV_DIR-python"
  TOOLS_DIR="$VENV_DIR-tools"
  EXCHANGE_ROOT="$STATE_ROOT/exchange"
  RUNNER_EXEC="$BIN_DIR/agentkit-runner-exec"
  SAFE_PATH="$BIN_DIR"
  [[ "$BIN_DIR" == "/usr/bin" ]] || SAFE_PATH="$SAFE_PATH:/usr/bin"
  [[ "$BIN_DIR" == "/bin" ]] || SAFE_PATH="$SAFE_PATH:/bin"
  readonly VENV_DIR BIN_DIR CONFIG_DIR STATE_ROOT RUNNER_ROOT DEPLOY_HOME PYTHON_DIR TOOLS_DIR EXCHANGE_ROOT RUNNER_EXEC SAFE_PATH
}

layout_value() {
  case "$1" in
    prefix) printf '%s' "$VENV_DIR" ;;
    bin_dir) printf '%s' "$BIN_DIR" ;;
    etc_dir) printf '%s' "$CONFIG_DIR" ;;
    state_dir) printf '%s' "$STATE_ROOT" ;;
    runner_root) printf '%s' "$RUNNER_ROOT" ;;
    *) die "unknown layout key: $1" ;;
  esac
}

layout_yaml() {
  local key
  printf '# agent-kit system layout (generated by install.sh; re-run it instead of editing).\n'
  for key in "${LAYOUT_KEYS[@]}"; do printf '%s: %s\n' "$key" "$(layout_value "$key")"; done
}

# Values were validated by finalize_layout (no quotes, backslashes or spaces), so plain quoting is exact.
layout_module() {
  local key
  printf '"""Generated by install.sh --system: the effective system layout. Do not edit; re-run install.sh."""\n\n'
  printf 'LAYOUT = {\n'
  for key in "${LAYOUT_KEYS[@]}"; do printf '    "%s": "%s",\n' "$key" "$(layout_value "$key")"; done
  printf '}\n'
}

# --------------------------------------------------------------------------------------------------
# System part (root)
# --------------------------------------------------------------------------------------------------

install_venv() {
  local cache
  cache="$(mktemp -d)"
  create_venv "$VENV_DIR" "$ANY_PYTHON_MINOR" "$cache"
  UV_CACHE_DIR="$cache" "$(find_uv)" pip install --python "$VENV_DIR/bin/python" \
    --reinstall-package agentkit "$KIT_DIR"
  rm -rf "$cache"
  write_layout_module
  secure_tree "$VENV_DIR"
  secure_tree "$PYTHON_DIR"
  log "venv: $VENV_DIR (root-owned, read-only for others)"
}

# The installed tools read their layout from this root-owned module, never from env vars or cwd.
write_layout_module() {
  local package_dir
  package_dir="$("$VENV_DIR/bin/python" -I -c 'import agentkit, os; print(os.path.dirname(agentkit.__file__))')"
  [[ -d "$package_dir" && "$package_dir" == "$VENV_DIR"/* ]] || die "agentkit package not found inside $VENV_DIR"
  layout_module >"$package_dir/_layout.py"
  log "layout: $package_dir/_layout.py (generated, root-owned)"
}

# Earlier installs with other locations are left in place: warn so the admin can remove them.
warn_about_previous_layout() {
  local file key old new
  local -a files=("$CONFIG_DIR/layout.yaml")
  [[ "$CONFIG_DIR" == "$DEFAULT_ETC_DIR" ]] || files+=("$DEFAULT_ETC_DIR/layout.yaml")
  for file in "${files[@]}"; do
    [[ -f "$file" ]] || continue
    for key in "${LAYOUT_KEYS[@]}"; do
      old="$(sed -n "s/^$key: //p" "$file" | head -n 1)"
      new="$(layout_value "$key")"
      if [[ -n "$old" && "$old" != "$new" ]]; then
        warn "$file: previous $key was $old, now $new. The old location is NOT removed; clean it up yourself"
        warn "  (old symlinks, venv, config, state or sudoers paths) once nothing uses it any more."
      fi
    done
  done
}

write_layout_file() {
  local tmp
  install -d -o root -g root -m 0755 "$CONFIG_DIR"
  tmp="$(mktemp)"
  layout_yaml >"$tmp"
  install -o root -g root -m 0644 "$tmp" "$CONFIG_DIR/layout.yaml"
  rm -f "$tmp"
  log "layout: $CONFIG_DIR/layout.yaml (root:root 0644)"
}

link_entry_points() {
  local name
  install -d -o root -g root -m 0755 "$BIN_DIR"
  for name in "${ENTRY_POINTS[@]}"; do
    [[ -x "$VENV_DIR/bin/$name" ]] || die "entry point missing in venv: $name"
    ln -sfn "$VENV_DIR/bin/$name" "$BIN_DIR/$name"
  done
  log "entry points linked into $BIN_DIR"
}

user_home() { getent passwd "$1" | cut -d: -f6; }

# --no-deploy on a server that had deploy: say what is left, delete nothing.
warn_about_deploy_leftovers() {
  local name
  local -a left=()
  if id -u "$DEPLOY_USER" >/dev/null 2>&1; then left+=("the deploy user $DEPLOY_USER"); fi
  for name in $(project_names); do
    if [[ -d "$STATE_ROOT/$name" ]]; then left+=("$STATE_ROOT/$name"); fi
  done
  ((${#left[@]} > 0)) || return 0
  warn "deploy is off (--no-deploy), but these are left from an earlier install: ${left[*]}."
  warn "  Nothing uses them now; remove them yourself if you do not turn deploy back on (--deploy)."
}

ensure_deploy_user() {
  local home
  if id -u "$DEPLOY_USER" >/dev/null 2>&1; then
    home="$(user_home "$DEPLOY_USER")"
    [[ -z "$DEPLOY_HOME" || "$DEPLOY_HOME" == "$home" ]] \
      || warn "deploy user $DEPLOY_USER already exists with home $home; --deploy-home $DEPLOY_HOME ignored"
    log "deploy user exists: $DEPLOY_USER (home $home)"
    return
  fi
  if [[ -n "$DEPLOY_HOME" ]]; then
    useradd --system --create-home --home-dir "$DEPLOY_HOME" --shell /bin/bash "$DEPLOY_USER"
  else
    useradd --system --create-home --shell /bin/bash "$DEPLOY_USER"
  fi
  home="$(user_home "$DEPLOY_USER")"
  chmod 0700 "$home"
  log "created deploy user: $DEPLOY_USER (home $home, 0700)"
}

valid_remote_url() { [[ "$1" =~ ^[A-Za-z0-9@:/._~+-]+$ && "$1" != -* ]]; }

# Keep a hand-added token_file line (HTTPS remotes) when rewriting the generated config.
existing_token_line() {
  local file
  for file in "$1" "$1.disabled"; do
    [[ -f "$file" ]] || continue
    grep -E '^token_file: ' "$file" || true
    return 0
  done
}

write_deploy_config() {
  local tmp token_line config
  config="$(deploy_config_file "$(current_project_name)")"
  install -d -o root -g root -m 0755 "$CONFIG_DIR" "$CONFIG_DIR/deploy.d"
  token_line="$(existing_token_line "$config")"
  tmp="$(mktemp)"
  printf 'project_root: %s\nremote_url: %s\nstate_dir: %s\n' "$PROJECT" "$REMOTE_URL" "$STATE_DIR" >"$tmp"
  [[ -z "$ADMIN_REMOTE_URL" ]] || printf 'admin_remote_url: %s\n' "$ADMIN_REMOTE_URL" >>"$tmp"
  [[ -z "$token_line" ]] || printf '%s\n' "$token_line" >>"$tmp"
  if [[ ! -f "$config" ]] || ! cmp -s "$tmp" "$config"; then
    install -o root -g root -m 0644 "$tmp" "$config"
  fi
  rm -f "$tmp" "$config.disabled"
  log "deploy config: $config (project_root: $PROJECT, remote_url: $REMOTE_URL${ADMIN_REMOTE_URL:+, admin_remote_url: $ADMIN_REMOTE_URL})"
}

sudoers_text() {
  local deploy="$BIN_DIR/agentkit-deploy"
  printf '# agent-kit (generated by install.sh; re-run it instead of editing).\n'
  printf '# Both wrappers get a reset environment; callers may not pass variables through sudo.\n'
  printf 'Defaults!%s env_reset, !env_keep, secure_path="%s"\n' "$RUNNER_EXEC" "$SAFE_PATH"
  ! deploy_needed || printf 'Defaults!%s env_reset, !env_keep, secure_path="%s"\n' "$deploy" "$SAFE_PATH"
  printf 'Defaults:%s !setenv\n' "$ORCH_USER"
  printf 'Defaults:%s !setenv\n' "$RUNNER_USER"
  printf '# The orchestrator runs agents and repo code only as the runner user, only via the runner wrapper.\n'
  printf '%s ALL=(%s) NOPASSWD: %s *\n' "$ORCH_USER" "$RUNNER_USER" "$RUNNER_EXEC"
  if deploy_needed; then
    printf '# The deployer agent (runner user) may run only the deploy subcommands as the deploy user.\n'
    printf '%s ALL=(%s) NOPASSWD: %s check *, %s run *, %s smoke *, %s rollback *\n' \
      "$RUNNER_USER" "$DEPLOY_USER" "$deploy" "$deploy" "$deploy" "$deploy"
  else
    printf '# Deploy is off (--no-deploy): no deploy rule.\n'
  fi
}

write_sudoers() {
  local tmp
  tmp="$(mktemp)"
  sudoers_text >"$tmp"
  visudo -cf "$tmp" >/dev/null || { rm -f "$tmp"; die "generated sudoers file is invalid"; }
  install -o root -g root -m 0440 "$tmp" "$SUDOERS_FILE"
  rm -f "$tmp"
  verify_sudoers_effective
  warn_runner_reaches_orchestrator_home
  if deploy_needed; then
    log "sudoers: $SUDOERS_FILE (0440): $ORCH_USER -> ($RUNNER_USER) agentkit-runner-exec;" \
      "$RUNNER_USER -> ($DEPLOY_USER) agentkit-deploy check|run|smoke|rollback"
  else
    log "sudoers: $SUDOERS_FILE (0440): $ORCH_USER -> ($RUNNER_USER) agentkit-runner-exec (deploy is off)"
  fi
}

# `visudo -cf` validates the drop-in on its own; sudo only reads it when /etc/sudoers includes
# /etc/sudoers.d. Never edit /etc/sudoers here: tell the admin instead.
sudoers_includes_dropins() {
  grep -qE '^[[:space:]]*[@#]includedir[[:space:]]+/etc/sudoers\.d/?[[:space:]]*$' /etc/sudoers
}

# The runner executes untrusted code. If it can enter the orchestrator's home, it can read every
# world-readable file there (notes, archives, tool logs), not only agent-kit's own files.
warn_runner_reaches_orchestrator_home() {
  local home
  home="$(getent passwd "$ORCH_USER" | cut -d: -f6)"
  [[ -n "$home" && -d "$home" ]] || return 0
  if sudo -u "$RUNNER_USER" test -x "$home" 2>/dev/null; then
    warn "$RUNNER_USER can enter $home: agents and agent-written code can read every world-readable file there."
    warn "  Recommended: chmod 750 $home (the deploy user keeps its own ACL to the project)."
    warn "  Install Claude Code for $RUNNER_USER itself, e.g. as $RUNNER_USER: curl -fsSL https://claude.ai/install.sh | bash"
  fi
}

require_sudoers_includedir() {
  sudoers_includes_dropins \
    || die "/etc/sudoers has no '@includedir /etc/sudoers.d' line, so $SUDOERS_FILE would be ignored." \
      "Add that line with 'visudo' (as root), then re-run this script."
}

# The only edit ever made to /etc/sudoers: append the includedir line to a copy, validate the copy
# with visudo, then replace the original (root:root 0440). Nothing else in the file changes.
ensure_sudoers_includedir() {
  local tmp
  [[ -f /etc/sudoers ]] || die "/etc/sudoers not found (is the sudo package installed?)"
  install -d -o root -g root -m 0750 /etc/sudoers.d
  if sudoers_includes_dropins; then
    log "sudoers: /etc/sudoers includes /etc/sudoers.d"
    return
  fi
  tmp="$(mktemp)"
  cat /etc/sudoers >"$tmp"
  [[ ! -s "$tmp" || -z "$(tail -c1 "$tmp")" ]] || printf '\n' >>"$tmp"
  printf '# Added by agent-kit install.sh: read the drop-ins in /etc/sudoers.d.\n@includedir /etc/sudoers.d\n' >>"$tmp"
  visudo -cf "$tmp" >/dev/null || { rm -f "$tmp"; die "could not add the includedir line to /etc/sudoers (visudo rejected it)"; }
  install -o root -g root -m 0440 "$tmp" /etc/sudoers
  rm -f "$tmp"
  log "sudoers: added '@includedir /etc/sudoers.d' to /etc/sudoers (checked with visudo -cf)"
}

# --------------------------------------------------------------------------------------------------
# Orchestrator user: runs cron/agentctl and holds the GitLab or GitHub token and webhooks. Created if missing.
# It must not be an admin, and the runner user (untrusted code) must not read its home.
# --------------------------------------------------------------------------------------------------

orchestrator_admin_rules() {
  sudo -l -U "$ORCH_USER" 2>/dev/null | grep -E '^[[:space:]]+\(.*\)[[:space:]]+(NOPASSWD:[[:space:]]*)?ALL[[:space:]]*$' || true
}

ensure_orchestrator_user() {
  local home mode rules
  if id -u "$ORCH_USER" >/dev/null 2>&1; then
    log "orchestrator user exists: $ORCH_USER"
  else
    useradd --create-home --shell /bin/bash "$ORCH_USER"
    log "created orchestrator user: $ORCH_USER"
  fi
  if grep -qxE "$ADMIN_GROUPS_RE" < <(id -nG "$ORCH_USER" | tr ' ' '\n'); then
    die "orchestrator user $ORCH_USER is in an admin group ($(id -nG "$ORCH_USER" | tr ' ' '\n' | grep -xE "$ADMIN_GROUPS_RE" | tr '\n' ' '))." \
      "Use a dedicated non-admin user (default: $DEFAULT_ORCH_USER) or remove it from those groups."
  fi
  rules="$(orchestrator_admin_rules)"
  [[ -z "$rules" ]] || die "orchestrator user $ORCH_USER has unrestricted sudo rules (sudo -l -U $ORCH_USER):" \
    "$rules" "Use a dedicated non-admin user (default: $DEFAULT_ORCH_USER) or remove those rules."
  home="$(user_home "$ORCH_USER")"
  [[ -n "$home" && -d "$home" ]] || die "home of $ORCH_USER not found: ${home:-<none>}"
  mode="$(stat -c '%a' "$home")"
  if (( (8#$mode & 8#007) != 0 )); then
    chmod o-rwx "$home"
    log "orchestrator home: $home was $mode, now closed to other users (o-rwx)"
  else
    log "orchestrator home: $home ($mode, closed to other users)"
  fi
}

verify_sudoers_effective() {
  require_sudoers_includedir
  grep -qF "$RUNNER_EXEC" < <(sudo -l -U "$ORCH_USER" 2>/dev/null) \
    || die "sudo does not apply $SUDOERS_FILE for $ORCH_USER (check: sudo -l -U $ORCH_USER)"
  if ! deploy_needed; then
    log "sudoers: verified with sudo -l -U $ORCH_USER (deploy is off: no deploy rule)"
    return 0
  fi
  grep -qF "$BIN_DIR/agentkit-deploy" < <(sudo -l -U "$RUNNER_USER" 2>/dev/null) \
    || die "sudo does not apply $SUDOERS_FILE for $RUNNER_USER (check: sudo -l -U $RUNNER_USER)"
  log "sudoers: verified with sudo -l -U $ORCH_USER and sudo -l -U $RUNNER_USER"
}

# --------------------------------------------------------------------------------------------------
# Runner user: every agent and all repo code (gate, build, infra-check) run as it. No secrets, no
# access to the orchestrator's project; it receives git bundles through the exchange dir.
# --------------------------------------------------------------------------------------------------

# The orchestrator opens the runner's outbox from the parent of the runner root downwards without
# following symlinks; nobody but root may replace entries in that parent. Changes nothing.
check_runner_root_parent() {
  local parent
  parent="$(dirname "$RUNNER_ROOT")"
  [[ ! -L "$parent" ]] || die "$parent (parent of the runner root) must not be a symlink"
  [[ ! -L "$RUNNER_ROOT" ]] || runner_move_needed \
    || die "the runner root $RUNNER_ROOT is a symlink to $(readlink "$RUNNER_ROOT");" \
      "after an interrupted move, re-run install.sh --update --runner-root $(readlink "$RUNNER_ROOT")"
  [[ ! -e "$parent" ]] || root_only_dir "$parent" || holds_only_runner_root "$parent" \
    || die "$parent (parent of the runner root) must be owned by root and not group/world-writable, and it" \
      "holds other files, so its owner is not changed; use a new directory, e.g. --runner-root $parent/agentkit"
}

# Creates the parent, or gives it the owner and mode it needs if it holds nothing but the runner root.
prepare_runner_root_parent() {
  local parent
  check_runner_root_parent
  parent="$(dirname "$RUNNER_ROOT")"
  if [[ ! -e "$parent" ]]; then
    install -d -o root -g root -m 0755 "$parent"
  elif ! root_only_dir "$parent"; then
    # From inside, checked again there: its owner could still swap the path for a link.
    (cd "$parent" && holds_only_runner_root . && chown root:root . && chmod 0755 .) \
      || die "could not make $parent (parent of the runner root) root's"
    log "$parent (parent of the runner root) now belongs to root (0755)"
  fi
  root_only_dir "$parent" || die "$parent (parent of the runner root) must be owned by root and not group/world-writable"
}

ensure_runner_user() {
  prepare_runner_root_parent
  if id -u "$RUNNER_USER" >/dev/null 2>&1; then
    log "runner user exists: $RUNNER_USER"
  else
    useradd --system --create-home --home-dir "$RUNNER_ROOT" --shell /bin/bash "$RUNNER_USER"
    log "created runner user: $RUNNER_USER (home $RUNNER_ROOT)"
  fi
  local home
  home="$(user_home "$RUNNER_USER")"
  [[ "$home" == "$RUNNER_ROOT" ]] \
    || warn "$RUNNER_USER's home is $home, not the runner root $RUNNER_ROOT (usermod -d $RUNNER_ROOT $RUNNER_USER)"
  install -d -o "$RUNNER_USER" -g "$(id -gn "$RUNNER_USER")" -m 0750 "$RUNNER_ROOT"
  local group
  group="$(id -gn "$ORCH_USER")"
  if grep -qxF "$group" < <(id -nG "$RUNNER_USER" | tr ' ' '\n'); then
    die "$RUNNER_USER is in $ORCH_USER's group $group; remove it (gpasswd -d $RUNNER_USER $group)"
  fi
  if grep -qxE "$ADMIN_GROUPS_RE" < <(id -nG "$RUNNER_USER" | tr ' ' '\n'); then
    die "$RUNNER_USER must not be in sudo/wheel/adm/docker"
  fi
  log "runner root: $RUNNER_ROOT (owner $RUNNER_USER, 0750)"
}

# The orchestrator reads finished bundles/artifacts from <runner_root>/<project>/outbox (without following
# symlinks); it needs to traverse the runner's home, nothing more.
grant_orchestrator_traverse() {
  if command -v setfacl >/dev/null 2>&1; then
    setfacl -m "u:$ORCH_USER:--x" "$RUNNER_ROOT"
    log "acl: $ORCH_USER may traverse $RUNNER_ROOT (no listing, no reading)"
  else
    chmod 0711 "$RUNNER_ROOT"
    warn "setfacl not found: $RUNNER_ROOT is now 0711 (everyone may traverse, nobody else may list or read) so $ORCH_USER can reach the runner's outbox"
  fi
}

prepare_exchange() {
  install -d -o root -g root -m 0755 "$STATE_ROOT"
  install -d -o "$ORCH_USER" -g "$(id -gn "$ORCH_USER")" -m 0755 "$EXCHANGE_ROOT"
  log "exchange: $EXCHANGE_ROOT (owner $ORCH_USER, 0755; bundles 0644, readable by $RUNNER_USER)"
}

# Keep hand-added env_file (API-key users) and max_bundle_bytes lines when rewriting the generated config.
existing_env_file_line() {
  [[ -f "$CONFIG_DIR/runner.yaml" ]] || return 0
  grep -E '^(env_file|max_bundle_bytes): ' "$CONFIG_DIR/runner.yaml" || true
}

write_runner_config() {
  local tmp env_line
  install -d -o root -g root -m 0755 "$CONFIG_DIR"
  env_line="$(existing_env_file_line)"
  tmp="$(mktemp)"
  printf 'runner_user: %s\nrunner_root: %s\nexchange_root: %s\n' \
    "$RUNNER_USER" "$RUNNER_ROOT" "$EXCHANGE_ROOT" >"$tmp"
  [[ -z "$env_line" ]] || printf '%s\n' "$env_line" >>"$tmp"
  if [[ -n "$RUNNER_ENV_FILE" ]] && ! grep -q '^env_file: ' "$tmp"; then
    printf 'env_file: %s\n' "$RUNNER_ENV_FILE" >>"$tmp"
  fi
  if [[ -f "$CONFIG_DIR/runner.yaml" ]] && cmp -s "$tmp" "$CONFIG_DIR/runner.yaml"; then
    rm -f "$tmp"
  else
    install -o root -g root -m 0644 "$tmp" "$CONFIG_DIR/runner.yaml"
    rm -f "$tmp"
  fi
  log "runner config: $CONFIG_DIR/runner.yaml (root:root 0644; its presence turns runner isolation on)"
}

# The runner user must not read anything of the orchestrator's project: no "other" bits on the root,
# and no ACL entry for it anywhere.
protect_project() {
  chmod o-rwx "$PROJECT"
  if command -v getfacl >/dev/null 2>&1 \
    && grep -qE "^(default:)?user:$RUNNER_USER:" < <(getfacl -R -p "$PROJECT" 2>/dev/null); then
    setfacl -R -x "u:$RUNNER_USER" "$PROJECT" 2>/dev/null || warn "could not remove every $RUNNER_USER ACL entry"
    find "$PROJECT" -type d -exec setfacl -d -x "u:$RUNNER_USER" {} + 2>/dev/null || true
    log "acl: removed $RUNNER_USER entries from $PROJECT"
  fi
  if runuser -u "$RUNNER_USER" -- test -x "$PROJECT"; then
    die "$RUNNER_USER can still enter $PROJECT (check group membership and ACLs)"
  fi
  log "project: $PROJECT is o-rwx; $RUNNER_USER has no access"
}

# Deploy-owned state: records, logs, the git mirror and staged artifact copies. The records (*.json, 0644)
# are readable by the agent user (the orchestrator ingests them); logs/ holds full Ansible output and is
# deploy-only (0700, files 0600). Everything is writable only by the deploy user.
prepare_state_dir() {
  install -d -o root -g root -m 0755 "$STATE_ROOT"
  install -d -o "$DEPLOY_USER" -g "$(id -gn "$DEPLOY_USER")" -m 0755 "$STATE_DIR"
  install -d -o "$DEPLOY_USER" -g "$(id -gn "$DEPLOY_USER")" -m 0700 "$STATE_DIR/logs"
  find "$STATE_DIR/logs" -type f -exec chmod 0600 {} +
  log "deploy state: $STATE_DIR (owner $DEPLOY_USER, 0755; logs/ 0700, deploy user only)"
}

grant_traverse_on_ancestors() {
  local dir
  dir="$(dirname "${1:-$PROJECT}")"
  while [[ "$dir" != "/" ]]; do
    if ! runuser -u "$DEPLOY_USER" -- test -x "$dir"; then
      setfacl -m "u:$DEPLOY_USER:--x" "$dir"
      log "acl: $DEPLOY_USER may traverse $dir"
    fi
    dir="$(dirname "$dir")"
  done
}

grant_project_read() {
  if ! command -v setfacl >/dev/null 2>&1; then
    warn "setfacl not found; give $DEPLOY_USER read access to $PROJECT yourself, e.g.:"
    warn "  usermod -aG $(id -gn "$ORCH_USER") $DEPLOY_USER && chmod -R g+rX $PROJECT"
    warn "  and make every parent directory of $PROJECT traversable (g+x or o+x)."
    return
  fi
  grant_traverse_on_ancestors
  # Access ACL on existing files, default ACL on directories so new files inherit read access.
  setfacl -R -m "u:$DEPLOY_USER:rX" "$PROJECT"
  find "$PROJECT" -type d -exec setfacl -d -m "u:$DEPLOY_USER:rX" {} +
  log "acl: $DEPLOY_USER has read access to $PROJECT (incl. default ACLs for new files)"
}

# Admin repo mode with a local hub (a path, e.g. <admin dir>.git): the deploy user mirrors it, so it needs
# read access there too. A hub reached over the network needs a read-only key or token instead.
grant_admin_hub_read() {
  local hub="${ADMIN_REMOTE_URL#file://}"
  [[ "$hub" == /* ]] || return 0
  [[ -d "$hub" ]] || die "admin repo hub not found: $hub"
  hub="$(cd "$hub" && pwd -P)"
  if ! command -v setfacl >/dev/null 2>&1; then
    warn "setfacl not found; give $DEPLOY_USER read access to $hub yourself"
    return
  fi
  grant_traverse_on_ancestors "$hub"
  setfacl -R -m "u:$DEPLOY_USER:rX" "$hub"
  find "$hub" -type d -exec setfacl -d -m "u:$DEPLOY_USER:rX" {} +
  log "acl: $DEPLOY_USER has read access to the admin repo hub $hub"
}

# The profile of an admin repo mode project has an admin_repo section.
project_in_admin_mode() { [[ -f "$PROJECT/.agents/profile.yaml" ]] && grep -q '^admin_repo:' "$PROJECT/.agents/profile.yaml"; }

# Older versions let the deploy user run git in the agent-owned repository; it now uses its own mirror.
remove_stale_safe_directory() {
  if grep -qxF "$PROJECT" < <(git config --system --get-all safe.directory 2>/dev/null); then
    git config --system --fixed-value --unset-all safe.directory "$PROJECT"
    log "git safe.directory (system) removed for $PROJECT (no longer needed)"
  fi
}

check_system_tools() {
  local tool
  for tool in git ansible-playbook ansible-galaxy; do
    command -v "$tool" >/dev/null 2>&1 \
      || warn "$tool not on root's PATH; the deploy user needs it on sudo's secure_path (install system-wide)"
  done
}

system_install() {
  local name
  [[ "$(id -u)" -eq 0 ]] || die "--system must run as root (sudo ./install.sh --system ...)"
  valid_user_name "$ORCH_USER" || die "invalid orchestrator user name: $ORCH_USER"
  valid_user_name "$DEPLOY_USER" || die "invalid deploy user name: $DEPLOY_USER"
  [[ "$ORCH_USER" != "$DEPLOY_USER" && "$ORCH_USER" != "root" && "$ORCH_USER" != "$RUNNER_USER" ]] \
    || die "the orchestrator user must be a non-root user different from the deploy and runner users"
  # --update has every project in the arrays already; --system adds or updates the one it is given.
  if [[ "$UPDATE" -eq 0 ]]; then
    load_projects
    if runner_move_needed && [[ -f "$CONFIG_DIR/install.conf" ]]; then
      # Only --update pauses the pipelines, which a move needs.
      ((${#PROJECT_PATHS[@]} == 0)) || die "the runner root is $(installed_runner_root);" \
        "to move it, run install.sh --update --runner-root $RUNNER_ROOT"
      move_runner_root
    fi
    # The interactive install clones the project later (fetch_project).
    [[ -z "$PROJECT" || ( "$INTERACTIVE" -eq 1 && ! -d "$PROJECT" ) ]] || resolve_project
    check_project_options
    [[ -z "$PROJECT" ]] || register_project
  fi
  step dependencies
  ensure_dependencies
  step orchestrator
  ensure_sudoers_includedir
  ensure_orchestrator_user
  step program
  warn_about_previous_layout
  install_venv
  write_layout_file
  link_entry_points
  fetch_project
  step deploy
  if deploy_needed; then
    ensure_deploy_user
  else
    warn_about_deploy_leftovers
  fi
  step runner
  ensure_runner_user
  step claude
  install_claude_for_runner
  step docker
  setup_runner_docker
  step exchange
  grant_orchestrator_traverse
  prepare_exchange
  write_runner_config
  check_runner_docker
  step sudo
  write_sudoers
  write_project_confs # before the old deploy.yaml moves: an interrupted run still knows the projects
  migrate_deploy_config
  step permissions
  if [[ "$UPDATE" -eq 1 ]]; then
    for name in $(project_names); do
      select_project "$name"
      setup_project
    done
  elif [[ -n "$PROJECT" ]]; then
    setup_project
  elif [[ ${#PROJECT_PATHS[@]} -eq 0 ]] && deploy_needed; then
    warn "no --project given: the deploy config, state dir and ACLs were not set up"
    warn "  Clone the project as $ORCH_USER (e.g. into $(user_home "$ORCH_USER")/projects/<name>), then re-run"
    warn "  this command with --project <path> --remote-url <git-url>."
  fi
  step save
  check_system_tools
  write_install_conf
  [[ "$UPDATE" -eq 0 ]] || return 0
  if [[ "$INTERACTIVE" -eq 1 ]]; then
    print_checklist
    return 0
  fi
  log ""
  log "System part done. Next (as $ORCH_USER): ./install.sh ${PROJECT:-<project-path>}"
  if [[ "$INSTALL_CLAUDE" -eq 1 ]]; then
    log "One-time: log in to Claude Code as $RUNNER_USER with your subscription:   sudo -u $RUNNER_USER -i claude"
  else
    log "One-time: install Claude Code for $RUNNER_USER (--install-claude, system-wide, or in"
    log "$RUNNER_ROOT/.local/bin) and log in with your subscription:   sudo -u $RUNNER_USER -i claude"
  fi
  log "API-key users: add ANTHROPIC_API_KEY=... to the env file named in $CONFIG_DIR/runner.yaml"
  log "(owner $RUNNER_USER, mode 0600; with --no-docker create one and add 'env_file: <path>' there)."
  log "The project's toolchain (JDK, Node, ...) must be usable by $RUNNER_USER: the gate, the build and"
  log "the agents run as it."
  [[ "$DEPLOY" -eq 1 ]] || return 0
  log "Then as $DEPLOY_USER: put the SSH key in $(user_home "$DEPLOY_USER")/.ssh and the vault password file"
  log "at the profile's deploy.vault_password_file (owner $DEPLOY_USER, mode 0600). The deploy user also"
  log "needs read access to ${REMOTE_URL:-the remote} (read-only deploy key, or token_file in its deploy.d file)."
}

# --------------------------------------------------------------------------------------------------
# Project part (orchestrator OS user)
# --------------------------------------------------------------------------------------------------

# Kit-owned files: kept as they are by default, replaced by --force and --update-files.
copy_file() {
  local src="$1" dst="$2" verb="write  "
  if [[ -e "$dst" ]]; then
    if [[ "$FORCE" -eq 0 && "$UPDATE_FILES" -eq 0 ]] || cmp -s "$src" "$dst"; then
      log "  keep    ${dst#"$PROJECT"/}"
      return
    fi
    verb="update "
  fi
  install -D -m 0644 "$src" "$dst"
  CHANGED_FILES=$((CHANGED_FILES + 1))
  log "  $verb ${dst#"$PROJECT"/}"
}

# Files the user edits (profile, domain, product, backlog and design notes): --update-files only adds
# missing ones; only --force replaces them.
copy_user_file() {
  if [[ "$UPDATE_FILES" -eq 1 && -e "$2" ]]; then
    log "  keep    ${2#"$PROJECT"/} (yours)"
    return
  fi
  copy_file "$@"
}

# Files in a kit-owned project folder that the kit no longer ships: reported, never deleted.
report_stale_files() {
  local src_dir="$1" dst_dir="$2" skip="${3:-}" file rel
  [[ -d "$dst_dir" ]] || return 0
  while IFS= read -r -d '' file; do
    rel="${file#"$dst_dir"/}"
    [[ -n "$skip" && "$rel" == "$skip"/* ]] && continue
    [[ -e "$src_dir/$rel" ]] || warn "${file#"$PROJECT"/} is no longer shipped by the kit (left in place; delete it if unused)"
  done < <(find "$dst_dir" -type f -print0 | sort -z)
}

copy_tree() {
  local src_dir="$1" dst_dir="$2" rel
  while IFS= read -r -d '' file; do
    rel="${file#"$src_dir"/}"
    copy_file "$file" "$dst_dir/$rel"
  done < <(find "$src_dir" -type f -not -name '*.pyc' -not -path '*/__pycache__/*' -not -path '*/.ansible/*' -print0 | sort -z)
}

copy_kit_templates() {
  local entry
  for entry in "$KIT_DIR"/templates/*; do
    [[ "$(basename "$entry")" == "ansible" ]] && continue
    if [[ -d "$entry" ]]; then
      copy_tree "$entry" "$PROJECT/.agents/kit/templates/$(basename "$entry")"
    else
      copy_file "$entry" "$PROJECT/.agents/kit/templates/$(basename "$entry")"
    fi
  done
  copy_tree "$KIT_DIR/templates/ansible" "$PROJECT/.agents/kit/ansible"
}

# Deep merge: objects recursively, arrays as order-preserving union, scalars keep the existing value
# (the kit's value wins only with --force).
# shellcheck disable=SC2016  # jq program: $vars are jq variables, not shell
readonly JQ_MERGE='
def union($a; $b): reduce ($a + $b)[] as $x ([]; if any(.[]; . == $x) then . else . + [$x] end);
def merge($a; $b; $force):
  if ($a | type) == "object" and ($b | type) == "object" then
    reduce ($b | keys_unsorted[]) as $k ($a;
      .[$k] = (if has($k) then merge($a[$k]; $b[$k]; $force) else $b[$k] end))
  elif ($a | type) == "array" and ($b | type) == "array" then union($a; $b)
  elif $force then $b
  else $a end;
merge($existing[0]; $kit[0]; $force)
'

merge_settings() {
  local dst="$PROJECT/.claude/settings.json" src="$KIT_DIR/settings/settings.json" tmp force_json
  mkdir -p "$PROJECT/.claude"
  if [[ ! -f "$dst" ]]; then
    install -m 0644 "$src" "$dst"
    CHANGED_FILES=$((CHANGED_FILES + 1))
    log "  write   .claude/settings.json"
    return
  fi
  force_json=$([[ "$FORCE" -eq 1 ]] && echo true || echo false)
  jq empty "$dst" 2>/dev/null || die "$dst is not valid JSON; fix it and re-run"
  tmp="$(mktemp)"
  jq -n --slurpfile existing "$dst" --slurpfile kit "$src" --argjson force "$force_json" "$JQ_MERGE" >"$tmp"
  if jq -e --slurpfile a "$dst" --slurpfile b "$tmp" -n '$a[0] == $b[0]' >/dev/null; then
    rm -f "$tmp"
    log "  keep    .claude/settings.json (already contains the kit settings)"
  else
    mv "$tmp" "$dst"
    chmod 0644 "$dst"
    CHANGED_FILES=$((CHANGED_FILES + 1))
    log "  merge   .claude/settings.json"
  fi
}

update_gitignore() {
  local file="$PROJECT/.gitignore" entry added=0
  touch "$file"
  for entry in "${GITIGNORE_ENTRIES[@]}"; do
    if ! grep -qxF "$entry" "$file"; then
      [[ "$added" -eq 0 && -s "$file" && -n "$(tail -c1 "$file")" ]] && printf '\n' >>"$file"
      [[ "$added" -eq 0 ]] && printf '# agent-kit runtime state\n' >>"$file"
      printf '%s\n' "$entry" >>"$file"
      added=1
      CHANGED_FILES=$((CHANGED_FILES + 1))
    fi
  done
  log "  $([[ "$added" -eq 1 ]] && echo "update " || echo "keep   ") .gitignore"
}

init_database() {
  if command -v agentctl >/dev/null 2>&1; then
    agentctl --project "$PROJECT" db init
  elif command -v uv >/dev/null 2>&1; then
    uv run --quiet --project "$KIT_DIR" agentctl --project "$PROJECT" db init
  else
    die "neither agentctl nor uv found; run the system part first"
  fi
}

# Admin repo mode: make $PROJECT a checkout of the admin hub before the kit files go in.
prepare_admin_repo() {
  [[ -n "$CODE_URL" ]] || die "--admin-repo needs --code-url <git URL of the code repository>"
  valid_remote_url "$CODE_URL" || die "invalid --code-url: $CODE_URL"
  [[ -z "$ADMIN_URL" ]] || valid_remote_url "$ADMIN_URL" || die "invalid --admin-url: $ADMIN_URL"
  [[ "$UPDATE_FILES" -eq 0 ]] || die "--admin-repo creates an admin repo; update one with --update-files <admin-dir>"
  local dir="${PROJECT%/}"
  if [[ -d "$dir/.git" ]]; then
    log "admin repo: $dir exists, keeping it"
  else
    [[ ! -e "$dir" ]] || [[ -z "$(ls -A "$dir")" ]] || die "$dir exists and is not empty (and not a git checkout)"
    if [[ -n "$ADMIN_URL" ]]; then
      git clone -q -- "$ADMIN_URL" "$dir" || die "cannot clone the admin repo from $ADMIN_URL"
      log "admin repo: cloned $ADMIN_URL into $dir"
    else
      [[ ! -e "$dir.git" ]] || die "$dir.git already exists; pass --admin-url $dir.git to use it"
      git init -q --bare -b "$ADMIN_BRANCH" "$dir.git"
      git clone -q -- "$dir.git" "$dir" 2>/dev/null
      log "admin repo: new local hub $dir.git, checkout $dir (no remote: back the hub up yourself)"
    fi
  fi
  ADMIN_BRANCH="$(git -C "$dir" symbolic-ref --short HEAD 2>/dev/null || printf '%s' "$ADMIN_BRANCH")"
}

# Admin repo mode: the profile gets admin_repo.
configure_admin_profile() {
  local profile="$PROJECT/.agents/profile.yaml"
  if grep -q '^admin_repo:' "$profile"; then return 0; fi
  {
    printf '\n# The kit'"'"'s files live in this separate admin repo; the agents work on the code repo below.\n'
    printf 'admin_repo:\n  code_remote_url: %s\n  default_branch: %s\n' "$CODE_URL" "$ADMIN_BRANCH"
  } >>"$profile"
  log "  set     .agents/profile.yaml: admin_repo (code: $CODE_URL)"
}

# Admin repo mode: the first commit of a new admin repo, pushed to the hub.
commit_admin_repo() {
  if git -C "$PROJECT" rev-parse --verify -q HEAD >/dev/null; then
    log "admin repo: has commits already; review and commit the changes yourself (git -C $PROJECT status)"
    return 0
  fi
  git -C "$PROJECT" config user.email >/dev/null \
    || die "set your git identity first (git config --global user.name/user.email), then re-run"
  git -C "$PROJECT" add -A
  git -C "$PROJECT" commit -q -m "agent-kit admin repo"
  git -C "$PROJECT" push -q -u origin "HEAD:refs/heads/$ADMIN_BRANCH"
  log "admin repo: initial commit pushed to $(git -C "$PROJECT" remote get-url origin) ($ADMIN_BRANCH)"
}

check_project_tools() {
  local tool
  for tool in git jq; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is required"
  done
}

project_install() {
  [[ -n "$PROJECT" ]] || { usage >&2; die "project path missing"; }
  [[ "$(id -u)" -ne 0 ]] || die "run the project part as the orchestrator OS user, not as root"
  [[ "$FORCE" -eq 0 || "$UPDATE_FILES" -eq 0 ]] || die "--force and --update-files exclude each other"
  check_project_tools
  [[ "$ADMIN_REPO" -eq 0 ]] || prepare_admin_repo
  [[ -d "$PROJECT" ]] || die "project path does not exist: $PROJECT"
  PROJECT="$(cd "$PROJECT" && pwd -P)"
  git -C "$PROJECT" rev-parse --git-dir >/dev/null 2>&1 || warn "$PROJECT is not a git repository yet"
  local mode=""
  [[ "$FORCE" -eq 0 ]] || mode=" (--force)"
  [[ "$UPDATE_FILES" -eq 0 ]] || mode=" (--update-files: kit files only)"
  log "Installing agent-kit project files into $PROJECT$mode"
  copy_tree "$KIT_DIR/agents" "$PROJECT/.claude/agents"
  copy_tree "$KIT_DIR/skills/configure-project" "$PROJECT/.claude/skills/configure-project"
  copy_tree "$KIT_DIR/skills/plan-backlog" "$PROJECT/.claude/skills/plan-backlog"
  copy_user_file "$KIT_DIR/templates/profile.yaml" "$PROJECT/.agents/profile.yaml"
  copy_user_file "$KIT_DIR/templates/domain.md" "$PROJECT/.agents/domain.md"
  copy_user_file "$KIT_DIR/templates/product.md" "$PROJECT/.agents/product.md"
  copy_user_file "$KIT_DIR/templates/backlog/README.md" "$PROJECT/backlog/README.md"
  copy_user_file "$KIT_DIR/templates/backlog/task.md" "$PROJECT/backlog/task.md"
  copy_user_file "$KIT_DIR/templates/design/README.md" "$PROJECT/design/README.md"
  copy_kit_templates
  if [[ "$UPDATE_FILES" -eq 1 ]]; then
    report_stale_files "$KIT_DIR/agents" "$PROJECT/.claude/agents"
    report_stale_files "$KIT_DIR/skills/configure-project" "$PROJECT/.claude/skills/configure-project"
    report_stale_files "$KIT_DIR/skills/plan-backlog" "$PROJECT/.claude/skills/plan-backlog"
    report_stale_files "$KIT_DIR/templates" "$PROJECT/.agents/kit/templates" ansible
    report_stale_files "$KIT_DIR/templates/ansible" "$PROJECT/.agents/kit/ansible"
  fi
  mkdir -p "$PROJECT/specs"
  [[ -e "$PROJECT/specs/.gitkeep" ]] || touch "$PROJECT/specs/.gitkeep"
  local dir
  for dir in "${RUNTIME_DIRS[@]}"; do mkdir -p "$PROJECT/.agents/$dir"; done
  merge_settings
  update_gitignore
  [[ "$ADMIN_REPO" -eq 0 ]] || configure_admin_profile
  init_database
  [[ "$ADMIN_REPO" -eq 0 ]] || commit_admin_repo
  if [[ "$UPDATE_FILES" -eq 1 ]]; then
    # Parsed by install.sh --update: keep the format.
    log "changed: $CHANGED_FILES files"
    return 0
  fi
  [[ "$NEXT_STEPS" -eq 1 ]] || return 0
  log ""
  if [[ "$ADMIN_REPO" -eq 1 ]]; then
    log "Done. The orchestrator clones the code repo into $PROJECT/.agents/code on its first run."
  fi
  suggest_registration
  log "Done. Next step: Run \`claude\`, then \`/configure-project\`"
  log "Then put your product description into .agents/product.md and run \`/plan-backlog\`"
}

# The project part ran before root knows the project: name the command. An existing install must not be
# re-run with --system for it, which would reset the machine options.
suggest_registration() {
  [[ ! -f "$(project_conf_file "$(current_project_name)")" ]] || return 0
  if [[ -f "$CONFIG_DIR/install.conf" ]]; then
    log "Register it with this install (root; without --no-deploy: --remote-url <git-url>):"
    log "  sudo ./install.sh --add-project $PROJECT --no-deploy"
  elif [[ "$ADMIN_REPO" -eq 1 ]]; then
    log "System part (root): sudo ./install.sh --system --no-deploy --project $PROJECT"
  fi
}

main() {
  local mode
  if wizard_requested "$@"; then
    # The only possible argument is --etc-dir, which the questions may change: nothing is left to parse.
    run_wizard "$@"
  else
    for mode in --update --add-project --remove-project; do
      args_contain "$mode" "$@" || continue
      [[ "$(id -u)" -eq 0 ]] || die "$mode must run as root (sudo ./install.sh $mode ...)"
      load_saved_options "$(etc_dir_from_args "$@")"
      snapshot_options
      load_projects
      clear_project
      [[ "$mode" != --update ]] || DEPLOY="" # empty: not given on the command line
      break
    done
    parse_args "$@"
  fi
  finalize_layout
  if [[ "$PRINT_LAYOUT" -eq 1 ]]; then
    layout_yaml
    exit 0
  fi
  if [[ "$PRINT_DEPS" -eq 1 ]]; then
    print_dependency_plan
    exit 0
  fi
  [[ $((UPDATE + ADD_PROJECT + SYSTEM + (${#REMOVE_PROJECT} > 0))) -le 1 ]] \
    || die "--system, --update, --add-project and --remove-project exclude each other"
  if [[ "$ADD_PROJECT" -eq 1 || -n "$REMOVE_PROJECT" ]]; then
    [[ "$UPDATE_FILES" -eq 0 && "$FORCE" -eq 0 && "$POSITIONAL_PROJECT" -eq 0 && "$ADMIN_REPO" -eq 0 ]] \
      || die "--add-project and --remove-project take no project part options"
    mark_overrides
    if [[ "$ADD_PROJECT" -eq 1 ]]; then add_project; else remove_project "$REMOVE_PROJECT"; fi
  elif [[ "$UPDATE" -eq 1 ]]; then
    [[ "$SYSTEM" -eq 0 && "$UPDATE_FILES" -eq 0 && "$FORCE" -eq 0 && "$POSITIONAL_PROJECT" -eq 0 ]] \
      || die "--update takes the --system options only (the project is --project <path>)"
    mark_overrides
    run_update
  elif [[ "$SYSTEM" -eq 1 ]]; then
    [[ "$UPDATE_FILES" -eq 0 ]] || die "--update-files is for the project part (as the orchestrator user)"
    [[ "$INTERACTIVE" -eq 0 ]] || confirm_install
    system_install
  else
    project_install
  fi
}

# Sourcing (tests) defines the functions only.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi

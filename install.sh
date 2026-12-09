#!/usr/bin/env bash
# agent-kit installer.
#
#   sudo ./install.sh --system [--deploy-user deploy] [--agent-user <user>]
#                         [--project <path> --remote-url <git-url>]
#       Root part, once per server: root-owned venv in /opt/agentkit, entry points in /usr/local/bin,
#       deploy OS user, /etc/agentkit/deploy.yaml, /etc/sudoers.d/agentkit, the deploy-owned state dir
#       (/var/lib/agentkit/<project>) and read access to the project for the deploy user.
#
#   ./install.sh [--force] <project-path>
#       Project part, as the agent OS user: agents, skill, settings merge, profile/domain templates,
#       backlog/specs skeleton, .gitignore entries, SQLite init. Never overwrites existing files
#       unless --force.
#
# Both parts are idempotent.
set -euo pipefail

KIT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly KIT_DIR
readonly VENV_DIR="/opt/agentkit"
readonly PYTHON_DIR="/opt/agentkit-python"
readonly BIN_DIR="/usr/local/bin"
readonly CONFIG_DIR="/etc/agentkit"
readonly SUDOERS_FILE="/etc/sudoers.d/agentkit"
readonly STATE_ROOT="/var/lib/agentkit"
readonly SAFE_PATH="/usr/local/bin:/usr/bin:/bin"
readonly MIN_PYTHON_MINOR=11
readonly ENTRY_POINTS=(
  agentctl agentkit-orchestrate agentkit-validate agentkit-deploy agentkit-infra-check
  agentkit-summary agentkit-statusline agentkit-guard agentkit-askpass
)
readonly GITIGNORE_ENTRIES=(
  .agents/logs/ .agents/state/ .agents/work/ .agents/reports/ .agents/artifacts/ .agents/deploy-results/
)
readonly RUNTIME_DIRS=(logs state work reports artifacts)

FORCE=0
SYSTEM=0
DEPLOY_USER="deploy"
AGENT_USER="${SUDO_USER:-}"
PROJECT=""
REMOTE_URL=""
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
  sudo ./install.sh --system [--deploy-user deploy] [--agent-user <user>]
                    [--project <path> --remote-url <git-url>]
  ./install.sh [--force] <project-path>
EOF
}

parse_args() {
  while (($# > 0)); do
    case "$1" in
      --system) SYSTEM=1 ;;
      --force) FORCE=1 ;;
      --deploy-user) DEPLOY_USER="${2:?--deploy-user needs a value}"; shift ;;
      --agent-user) AGENT_USER="${2:?--agent-user needs a value}"; shift ;;
      --project) PROJECT="${2:?--project needs a value}"; shift ;;
      --remote-url) REMOTE_URL="${2:?--remote-url needs a value}"; shift ;;
      -h | --help) usage; exit 0 ;;
      -*) usage >&2; die "unknown option: $1" ;;
      *) [[ -z "$PROJECT" ]] || die "only one project path allowed"; PROJECT="$1" ;;
    esac
    shift
  done
}

valid_user_name() { [[ "$1" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; }

# --------------------------------------------------------------------------------------------------
# System part (root)
# --------------------------------------------------------------------------------------------------

find_uv() {
  local candidate
  candidate="$(command -v uv || true)"
  if [[ -z "$candidate" && -n "${SUDO_USER:-}" ]]; then
    candidate="$(getent passwd "$SUDO_USER" | cut -d: -f6)/.local/bin/uv"
  fi
  [[ -n "$candidate" && -x "$candidate" ]] || die "uv not found (install it, or run with UV=/path/to/uv)"
  printf '%s' "$candidate"
}

system_python_ok() {
  /usr/bin/python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, $MIN_PYTHON_MINOR) else 1)" \
    2>/dev/null
}

install_venv() {
  local uv cache
  uv="${UV:-$(find_uv)}"
  cache="$(mktemp -d)"
  # Never let the venv point at a Python under /root (unreadable for other users).
  if system_python_ok; then
    UV_CACHE_DIR="$cache" "$uv" venv --allow-existing --python /usr/bin/python3 "$VENV_DIR"
  else
    log "system python3 < 3.$MIN_PYTHON_MINOR: installing a managed Python into $PYTHON_DIR"
    UV_CACHE_DIR="$cache" UV_PYTHON_INSTALL_DIR="$PYTHON_DIR" "$uv" python install "3.12"
    UV_CACHE_DIR="$cache" UV_PYTHON_INSTALL_DIR="$PYTHON_DIR" \
      "$uv" venv --allow-existing --python "3.12" --python-preference only-managed "$VENV_DIR"
  fi
  UV_CACHE_DIR="$cache" "$uv" pip install --python "$VENV_DIR/bin/python" \
    --reinstall-package agentkit "$KIT_DIR"
  rm -rf "$cache"
  chown -R root:root "$VENV_DIR"
  chmod -R go-w "$VENV_DIR"
  if [[ -d "$PYTHON_DIR" ]]; then
    chown -R root:root "$PYTHON_DIR"
    chmod -R go-w "$PYTHON_DIR"
  fi
  log "venv: $VENV_DIR (root-owned, read-only for others)"
}

link_entry_points() {
  local name
  for name in "${ENTRY_POINTS[@]}"; do
    [[ -x "$VENV_DIR/bin/$name" ]] || die "entry point missing in venv: $name"
    ln -sfn "$VENV_DIR/bin/$name" "$BIN_DIR/$name"
  done
  log "entry points linked into $BIN_DIR"
}

ensure_deploy_user() {
  if id -u "$DEPLOY_USER" >/dev/null 2>&1; then
    log "deploy user exists: $DEPLOY_USER"
    return
  fi
  useradd --system --create-home --home-dir "/home/$DEPLOY_USER" --shell /bin/bash "$DEPLOY_USER"
  chmod 0700 "/home/$DEPLOY_USER"
  log "created deploy user: $DEPLOY_USER (home /home/$DEPLOY_USER, 0700)"
}

valid_remote_url() { [[ "$1" =~ ^[A-Za-z0-9@:/._~+-]+$ && "$1" != -* ]]; }

# Keep a hand-added token_file line (HTTPS remotes) when rewriting the generated config.
existing_token_line() {
  [[ -f "$CONFIG_DIR/deploy.yaml" ]] || return 0
  grep -E '^token_file: ' "$CONFIG_DIR/deploy.yaml" || true
}

write_deploy_config() {
  local tmp token_line
  install -d -o root -g root -m 0755 "$CONFIG_DIR"
  token_line="$(existing_token_line)"
  tmp="$(mktemp)"
  printf 'project_root: %s\nremote_url: %s\nstate_dir: %s\n' "$PROJECT" "$REMOTE_URL" "$STATE_DIR" >"$tmp"
  [[ -z "$token_line" ]] || printf '%s\n' "$token_line" >>"$tmp"
  if [[ -f "$CONFIG_DIR/deploy.yaml" ]] && cmp -s "$tmp" "$CONFIG_DIR/deploy.yaml"; then
    rm -f "$tmp"
  else
    install -o root -g root -m 0644 "$tmp" "$CONFIG_DIR/deploy.yaml"
    rm -f "$tmp"
  fi
  log "deploy config: $CONFIG_DIR/deploy.yaml (project_root: $PROJECT, remote_url: $REMOTE_URL)"
}

write_sudoers() {
  local tmp bin="$BIN_DIR/agentkit-deploy"
  tmp="$(mktemp)"
  {
    printf '# agent-kit: the agent OS user may run only the deploy subcommands as the deploy user.\n'
    printf '# agentkit-deploy gets a reset environment; the agent may not pass variables through sudo.\n'
    printf 'Defaults!%s env_reset, !env_keep, secure_path="%s"\n' "$bin" "$SAFE_PATH"
    printf 'Defaults:%s !setenv\n' "$AGENT_USER"
    printf '%s ALL=(%s) NOPASSWD: %s check *, %s run *, %s smoke *, %s rollback *\n' \
      "$AGENT_USER" "$DEPLOY_USER" "$bin" "$bin" "$bin" "$bin"
  } >"$tmp"
  visudo -cf "$tmp" >/dev/null || { rm -f "$tmp"; die "generated sudoers file is invalid"; }
  install -o root -g root -m 0440 "$tmp" "$SUDOERS_FILE"
  rm -f "$tmp"
  log "sudoers: $SUDOERS_FILE (0440): $AGENT_USER -> ($DEPLOY_USER) agentkit-deploy check|run|smoke|rollback"
}

# Deploy-owned state: records, logs, the git mirror and staged artifact copies. Readable by the agent
# user (the orchestrator ingests the records), writable only by the deploy user.
prepare_state_dir() {
  install -d -o root -g root -m 0755 "$STATE_ROOT"
  install -d -o "$DEPLOY_USER" -g "$(id -gn "$DEPLOY_USER")" -m 0755 "$STATE_DIR"
  log "deploy state: $STATE_DIR (owner $DEPLOY_USER, 0755)"
}

grant_traverse_on_ancestors() {
  local dir
  dir="$(dirname "$PROJECT")"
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
    warn "  usermod -aG $(id -gn "$AGENT_USER") $DEPLOY_USER && chmod -R g+rX $PROJECT"
    warn "  and make every parent directory of $PROJECT traversable (g+x or o+x)."
    return
  fi
  grant_traverse_on_ancestors
  # Access ACL on existing files, default ACL on directories so new files inherit read access.
  setfacl -R -m "u:$DEPLOY_USER:rX" "$PROJECT"
  find "$PROJECT" -type d -exec setfacl -d -m "u:$DEPLOY_USER:rX" {} +
  log "acl: $DEPLOY_USER has read access to $PROJECT (incl. default ACLs for new files)"
}

# Older versions let the deploy user run git in the agent-owned repository; it now uses its own mirror.
remove_stale_safe_directory() {
  if git config --system --get-all safe.directory 2>/dev/null | grep -qxF "$PROJECT"; then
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
  [[ "$(id -u)" -eq 0 ]] || die "--system must run as root (sudo ./install.sh --system ...)"
  [[ -n "$AGENT_USER" ]] || die "--agent-user is required (or run through sudo)"
  valid_user_name "$AGENT_USER" || die "invalid agent user name: $AGENT_USER"
  valid_user_name "$DEPLOY_USER" || die "invalid deploy user name: $DEPLOY_USER"
  id -u "$AGENT_USER" >/dev/null 2>&1 || die "agent user does not exist: $AGENT_USER"
  [[ "$AGENT_USER" != "$DEPLOY_USER" && "$AGENT_USER" != "root" ]] \
    || die "the agent user must be a non-root user different from the deploy user"
  if [[ -n "$PROJECT" ]]; then
    [[ -n "$REMOTE_URL" ]] || die "--remote-url is required with --project (the deploy user mirrors it)"
    valid_remote_url "$REMOTE_URL" || die "invalid --remote-url: $REMOTE_URL"
  fi
  install_venv
  link_entry_points
  ensure_deploy_user
  write_sudoers
  if [[ -n "$PROJECT" ]]; then
    [[ -d "$PROJECT" ]] || die "project path does not exist: $PROJECT"
    PROJECT="$(cd "$PROJECT" && pwd -P)"
    STATE_DIR="$STATE_ROOT/$(basename "$PROJECT")"
    write_deploy_config
    prepare_state_dir
    grant_project_read
    remove_stale_safe_directory
  else
    warn "no --project given: /etc/agentkit/deploy.yaml, the deploy state dir and ACLs were not set up"
  fi
  check_system_tools
  log ""
  log "System part done. Next (as $AGENT_USER): ./install.sh ${PROJECT:-<project-path>}"
  log "Then as $DEPLOY_USER: put the SSH key in /home/$DEPLOY_USER/.ssh and the vault password file"
  log "at the profile's deploy.vault_password_file (owner $DEPLOY_USER, mode 0600). The deploy user also"
  log "needs read access to ${REMOTE_URL:-the remote} (read-only deploy key, or token_file in deploy.yaml)."
}

# --------------------------------------------------------------------------------------------------
# Project part (agent OS user)
# --------------------------------------------------------------------------------------------------

copy_file() {
  local src="$1" dst="$2"
  if [[ -e "$dst" && "$FORCE" -eq 0 ]]; then
    log "  keep    ${dst#"$PROJECT"/}"
    return
  fi
  install -D -m 0644 "$src" "$dst"
  log "  write   ${dst#"$PROJECT"/}"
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

check_project_tools() {
  local tool
  for tool in git jq; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is required"
  done
}

project_install() {
  [[ -n "$PROJECT" ]] || { usage >&2; die "project path missing"; }
  [[ -d "$PROJECT" ]] || die "project path does not exist: $PROJECT"
  [[ "$(id -u)" -ne 0 ]] || die "run the project part as the agent OS user, not as root"
  check_project_tools
  PROJECT="$(cd "$PROJECT" && pwd -P)"
  git -C "$PROJECT" rev-parse --git-dir >/dev/null 2>&1 || warn "$PROJECT is not a git repository yet"
  log "Installing agent-kit project files into $PROJECT$([[ "$FORCE" -eq 1 ]] && echo " (--force)")"
  copy_tree "$KIT_DIR/agents" "$PROJECT/.claude/agents"
  copy_tree "$KIT_DIR/skills/configure-project" "$PROJECT/.claude/skills/configure-project"
  copy_file "$KIT_DIR/templates/profile.yaml" "$PROJECT/.agents/profile.yaml"
  copy_file "$KIT_DIR/templates/domain.md" "$PROJECT/.agents/domain.md"
  copy_file "$KIT_DIR/templates/backlog/README.md" "$PROJECT/backlog/README.md"
  copy_file "$KIT_DIR/templates/backlog/task.md" "$PROJECT/backlog/task.md"
  copy_kit_templates
  mkdir -p "$PROJECT/specs"
  [[ -e "$PROJECT/specs/.gitkeep" ]] || touch "$PROJECT/specs/.gitkeep"
  local dir
  for dir in "${RUNTIME_DIRS[@]}"; do mkdir -p "$PROJECT/.agents/$dir"; done
  merge_settings
  update_gitignore
  init_database
  log ""
  log "Done. Next step: Run \`claude\`, then \`/configure-project\`"
}

main() {
  parse_args "$@"
  if [[ "$SYSTEM" -eq 1 ]]; then
    system_install
  else
    project_install
  fi
}

main "$@"

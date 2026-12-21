# shellcheck shell=bash
# Saved install options (<etc-dir>/install.conf) for install.sh --update.
#
# Sourced by install.sh; uses its globals and helpers (log, warn, die, valid_user_name, valid_layout_path,
# valid_remote_url, valid_memory_limit, valid_package_name, layout_value). Defines functions only.

readonly INSTALL_CONF_KEYS=(
  orchestrator_user deploy_user deploy_home project remote_url
  docker docker_data_dir runner_memory install_claude extra_packages kit_commit
)

# Where each option's value came from: default | saved | derived | override.
declare -A OPTION_SOURCE=()
# The kit commit the previous install recorded (install.conf), or "unknown".
SAVED_KIT_COMMIT="unknown"
# 1 when there was no install.conf and the options were derived from an older install.
DERIVED_OPTIONS=0

kit_git() { git -c safe.directory="$KIT_DIR" -C "$KIT_DIR" "$@"; }

# HEAD of the kit checkout, "<sha>-dirty" with uncommitted changes, "unknown" outside a git checkout.
current_kit_commit() {
  local head
  head="$(kit_git rev-parse HEAD 2>/dev/null)" || { printf 'unknown'; return 0; }
  [[ -z "$(kit_git status --porcelain 2>/dev/null)" ]] || head+="-dirty"
  printf '%s' "$head"
}

option_value() {
  case "$1" in
    orchestrator_user) printf '%s' "$ORCH_USER" ;;
    deploy_user) printf '%s' "$DEPLOY_USER" ;;
    deploy_home) printf '%s' "$DEPLOY_HOME" ;;
    project) printf '%s' "$PROJECT" ;;
    remote_url) printf '%s' "$REMOTE_URL" ;;
    docker) printf '%s' "$RUNNER_DOCKER" ;;
    docker_data_dir) printf '%s' "$DOCKER_DATA_DIR" ;;
    runner_memory) printf '%s' "$RUNNER_MEMORY" ;;
    install_claude) printf '%s' "$INSTALL_CLAUDE" ;;
    extra_packages) printf '%s' "${EXTRA_PACKAGES[*]}" ;;
    kit_commit) printf '%s' "$SAVED_KIT_COMMIT" ;;
    prefix | bin_dir | etc_dir | state_dir | runner_root) layout_value "$1" ;;
    *) die "unknown install option: $1" ;;
  esac
}

valid_project_path() { [[ "$1" == /* && "$1" != *$'\n'* ]]; }
valid_flag() { [[ "$1" == 0 || "$1" == 1 ]]; }

# Set one option from a saved or derived value. Returns 1 for an invalid value, 2 for an unknown key.
set_option() {
  local key="$1" value="$2" name
  local -a names
  case "$key" in
    orchestrator_user) valid_user_name "$value" || return 1; ORCH_USER="$value" ;;
    deploy_user) valid_user_name "$value" || return 1; DEPLOY_USER="$value" ;;
    deploy_home) [[ -z "$value" ]] || valid_layout_path "$value" || return 1; DEPLOY_HOME="$value" ;;
    project) [[ -z "$value" ]] || valid_project_path "$value" || return 1; PROJECT="$value" ;;
    remote_url) [[ -z "$value" ]] || valid_remote_url "$value" || return 1; REMOTE_URL="$value" ;;
    docker) valid_flag "$value" || return 1; RUNNER_DOCKER="$value" ;;
    docker_data_dir) [[ -z "$value" ]] || valid_layout_path "$value" || return 1; DOCKER_DATA_DIR="$value" ;;
    runner_memory) valid_memory_limit "$value" || return 1; RUNNER_MEMORY="$value" ;;
    install_claude) valid_flag "$value" || return 1; INSTALL_CLAUDE="$value" ;;
    extra_packages)
      read -r -a names <<<"$value"
      for name in "${names[@]}"; do valid_package_name "$name" || return 1; done
      EXTRA_PACKAGES=("${names[@]}") ;;
    kit_commit) [[ "$value" =~ ^([0-9a-f]{7,64}(-dirty)?|unknown)$ ]] || return 1; SAVED_KIT_COMMIT="$value" ;;
    prefix) valid_layout_path "$value" || return 1; VENV_DIR="$value" ;;
    bin_dir) valid_layout_path "$value" || return 1; BIN_DIR="$value" ;;
    etc_dir) valid_layout_path "$value" || return 1 ;; # where the file was found; --etc-dir decides
    state_dir) valid_layout_path "$value" || return 1; STATE_ROOT="$value" ;;
    runner_root) valid_layout_path "$value" || return 1; RUNNER_ROOT="$value" ;;
    *) return 2 ;;
  esac
}

# set_option for a value read from <file>:<line>, recording its source; any problem stops the install.
apply_saved_option() {
  local file="$1" line="$2" key="$3" value="$4" source="$5" rc=0
  set_option "$key" "$value" || rc=$?
  case "$rc" in
    0) OPTION_SOURCE[$key]="$source" ;;
    2) die "$file:$line: unknown key '$key'" ;;
    *) die "$file:$line: invalid $key: '$value'" ;;
  esac
}

install_conf_text() {
  local key
  printf '# agent-kit install options (written by install.sh --system; re-run it instead of editing).\n'
  printf '# install.sh --update reuses them; options given to it on the command line replace them here.\n'
  for key in "${INSTALL_CONF_KEYS[@]}"; do
    if [[ "$key" == kit_commit ]]; then
      printf 'kit_commit=%s\n' "$(current_kit_commit)"
    else
      printf '%s=%s\n' "$key" "$(option_value "$key")"
    fi
  done
}

write_install_conf() {
  local tmp
  tmp="$(mktemp)"
  install_conf_text >"$tmp"
  install -o root -g root -m 0644 "$tmp" "$CONFIG_DIR/install.conf"
  rm -f "$tmp"
  log "install options: $CONFIG_DIR/install.conf (install.sh --update reuses them)"
}

# key=value lines; blank lines and comments are skipped. Never sourced.
load_install_conf() {
  local file="$1" raw n=0
  while IFS= read -r raw || [[ -n "$raw" ]]; do
    n=$((n + 1))
    [[ -z "$raw" || "$raw" == \#* ]] && continue
    [[ "$raw" =~ ^([a-z_]+)=(.*)$ ]] || die "$file:$n: expected key=value"
    apply_saved_option "$file" "$n" "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" saved
  done <"$file"
}

# "key: value" lines as written by layout_yaml.
load_layout_yaml() {
  local file="$1" raw n=0
  while IFS= read -r raw || [[ -n "$raw" ]]; do
    n=$((n + 1))
    [[ -z "$raw" || "$raw" == \#* ]] && continue
    [[ "$raw" =~ ^([a-z_]+):\ (.*)$ ]] || die "$file:$n: expected 'key: value'"
    apply_saved_option "$file" "$n" "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" saved
  done <"$file"
}

yaml_value() { sed -n "s/^$1: //p" "$2" | head -n 1; }

# Installs from before install.conf: rebuild the options from what they left behind. Only values that
# are found are set; everything else keeps its default.
#   derive_install_options <deploy.yaml> <sudoers file> <daemon.json> <slice drop-in>
derive_install_options() {
  local deploy_yaml="$1" sudoers="$2" daemon_json="$3" slice="$4" value
  if [[ -r "$deploy_yaml" ]]; then
    value="$(yaml_value project_root "$deploy_yaml")"
    [[ -z "$value" ]] || apply_saved_option "$deploy_yaml" 0 project "$value" derived
    value="$(yaml_value remote_url "$deploy_yaml")"
    [[ -z "$value" ]] || apply_saved_option "$deploy_yaml" 0 remote_url "$value" derived
  fi
  if [[ -r "$sudoers" ]]; then
    value="$(sed -n "s/^\([a-z_][a-z0-9_-]*\) ALL=($RUNNER_USER) NOPASSWD: .*/\1/p" "$sudoers" | head -n 1)"
    [[ -z "$value" ]] || apply_saved_option "$sudoers" 0 orchestrator_user "$value" derived
    value="$(sed -n "s/^$RUNNER_USER ALL=(\([a-z_][a-z0-9_-]*\)) NOPASSWD: .*/\1/p" "$sudoers" | head -n 1)"
    [[ -z "$value" ]] || apply_saved_option "$sudoers" 0 deploy_user "$value" derived
  fi
  if [[ -r "$daemon_json" ]]; then
    value="$(sed -n 's/.*"data-root"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$daemon_json" | head -n 1)"
    [[ -z "$value" ]] || apply_saved_option "$daemon_json" 0 docker_data_dir "$value" derived
  fi
  if [[ -r "$slice" ]]; then
    value="$(sed -n 's/^MemoryMax=//p' "$slice" | head -n 1)"
    [[ -z "$value" ]] || apply_saved_option "$slice" 0 runner_memory "$value" derived
  fi
}

# The etc dir from the command line (--etc-dir), before the options are parsed.
etc_dir_from_args() {
  local dir="$DEFAULT_ETC_DIR"
  while (($# > 0)); do
    if [[ "$1" == --etc-dir && $# -gt 1 ]]; then
      dir="$2"
      shift
    fi
    shift
  done
  strip_trailing_slashes "$dir"
}

# Saved values first (install.conf and layout.yaml, or derived from an older install); the command line,
# parsed afterwards, overrides them.
load_saved_options() {
  local etc="$1" uid slice=""
  CONFIG_DIR="$etc"
  [[ -f "$etc/layout.yaml" || -f "$etc/install.conf" || -f "$etc/deploy.yaml" ]] \
    || die "no earlier install found in $etc: run install.sh --system first (or pass --etc-dir)"
  [[ ! -f "$etc/layout.yaml" ]] || load_layout_yaml "$etc/layout.yaml"
  if [[ -f "$etc/install.conf" ]]; then
    load_install_conf "$etc/install.conf"
    return 0
  fi
  if uid="$(id -u "$RUNNER_USER" 2>/dev/null)"; then
    slice="/etc/systemd/system/user-$uid.slice.d/agentkit.conf"
  fi
  derive_install_options "$etc/deploy.yaml" "$SUDOERS_FILE" "$RUNNER_ROOT/.config/docker/daemon.json" "$slice"
  DERIVED_OPTIONS=1
}

readonly SHOWN_OPTIONS=(
  orchestrator_user deploy_user deploy_home project remote_url docker docker_data_dir runner_memory
  install_claude extra_packages prefix bin_dir etc_dir state_dir runner_root
)

declare -A OPTION_SNAPSHOT=()

snapshot_options() {
  local key
  for key in "${SHOWN_OPTIONS[@]}"; do OPTION_SNAPSHOT[$key]="$(option_value "$key")"; done
}

# After parse_args: a value that differs from the snapshot came from the command line.
mark_overrides() {
  local key
  for key in "${SHOWN_OPTIONS[@]}"; do
    if [[ "$(option_value "$key")" != "${OPTION_SNAPSHOT[$key]}" ]]; then
      OPTION_SOURCE[$key]=override
    fi
  done
}

# --------------------------------------------------------------------------------------------------
# Backup before an update: pipeline state, the kit's project files, the old options and kit commit
# --------------------------------------------------------------------------------------------------

readonly BACKUP_PROJECT_PATHS=(.claude/agents .claude/skills .claude/settings.json .agents/kit)
# SQLite's backup API: a consistent copy even while a WAL file is in use.
readonly SQLITE_BACKUP_PY='import sqlite3, sys
src = sqlite3.connect(sys.argv[1])
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close()
src.close()'

# Run a command as the orchestrator user with a clean environment (directly when already that user).
as_orchestrator() {
  local home
  if [[ "$(id -un)" == "$ORCH_USER" ]]; then
    "$@"
    return
  fi
  home="$(user_home "$ORCH_USER")"
  runuser -u "$ORCH_USER" -- env -i HOME="$home" USER="$ORCH_USER" LOGNAME="$ORCH_USER" \
    PATH="$SAFE_PATH" LANG=C.UTF-8 "$@"
}

backup_python() {
  if [[ -x "$VENV_DIR/bin/python" ]]; then
    printf '%s' "$VENV_DIR/bin/python"
  else
    command -v python3 || die "python3 not found (needed to back up the pipeline database)"
  fi
}

# .agents/state: databases through SQLite, other files as they are; WAL, shm and journal files are left out.
backup_state() {
  local src="$1" dst="$2" entry name python
  as_orchestrator mkdir -m 0700 "$dst"
  [[ -d "$src" ]] || return 0
  python="$(backup_python)"
  for entry in "$src"/* "$src"/.[!.]*; do
    [[ -e "$entry" ]] || continue
    name="$(basename "$entry")"
    case "$name" in
      *.db-wal | *.db-shm | *.db-journal) ;;
      *.db) as_orchestrator "$python" -I -c "$SQLITE_BACKUP_PY" "$entry" "$dst/$name" ;;
      *) as_orchestrator cp -a "$entry" "$dst/" ;;
    esac
  done
}

backup_project_files() {
  local project="$1" dest="$2" path
  local -a parts=()
  for path in "${BACKUP_PROJECT_PATHS[@]}"; do
    if [[ -e "$project/$path" ]]; then parts+=("$path"); fi
  done
  if ((${#parts[@]} > 0)); then
    as_orchestrator tar -czf "$dest" -C "$project" "${parts[@]}"
  fi
}

# Creates <backup root>/<project>-<UTC time>/ (orchestrator-owned, 0700) and sets BACKUP_DIR.
#   create_backup <project> <backup root> <new kit commit>
create_backup() {
  local project="$1" root="$2" new_commit="$3"
  BACKUP_DIR="$root/$(basename "$project")-$(date -u +%Y%m%dT%H%M%SZ)"
  as_orchestrator mkdir -p "$root"
  as_orchestrator chmod 0700 "$root"
  as_orchestrator mkdir -m 0700 "$BACKUP_DIR"
  backup_state "$project/.agents/state" "$BACKUP_DIR/state"
  backup_project_files "$project" "$BACKUP_DIR/project-files.tar.gz"
  if [[ -f "$CONFIG_DIR/install.conf" ]]; then
    as_orchestrator tee "$BACKUP_DIR/install.conf" <"$CONFIG_DIR/install.conf" >/dev/null
  fi
  printf 'project=%s\nold_kit_commit=%s\nnew_kit_commit=%s\ncreated=%s\n' "$project" "$SAVED_KIT_COMMIT" \
    "$new_commit" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" | as_orchestrator tee "$BACKUP_DIR/kit.txt" >/dev/null
  log "backup: $BACKUP_DIR ($(du -sh "$BACKUP_DIR" | cut -f1))"
}

# shellcheck shell=bash
# Saved install options (<etc-dir>/install.conf) for install.sh --update.
#
# Sourced by install.sh; uses its globals and helpers (log, warn, die, valid_user_name, valid_layout_path,
# valid_remote_url, valid_memory_limit, valid_package_name, layout_value). Defines functions only.

readonly INSTALL_CONF_KEYS=(
  orchestrator_user deploy_user deploy_home project remote_url admin_remote_url deploy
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
    admin_remote_url) printf '%s' "$ADMIN_REMOTE_URL" ;;
    deploy) printf '%s' "$DEPLOY" ;;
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
    admin_remote_url) [[ -z "$value" ]] || valid_remote_url "$value" || return 1; ADMIN_REMOTE_URL="$value" ;;
    deploy) valid_flag "$value" || return 1; DEPLOY="$value" ;;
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
    value="$(yaml_value admin_remote_url "$deploy_yaml")"
    [[ -z "$value" ]] || apply_saved_option "$deploy_yaml" 0 admin_remote_url "$value" derived
  fi
  if [[ -r "$sudoers" ]]; then
    value="$(sed -n "s/^\([a-z_][a-z0-9_-]*\) ALL=($RUNNER_USER) NOPASSWD: .*/\1/p" "$sudoers" | head -n 1)"
    [[ -z "$value" ]] || apply_saved_option "$sudoers" 0 orchestrator_user "$value" derived
    value="$(sed -n "s/^$RUNNER_USER ALL=(\([a-z_][a-z0-9_-]*\)) NOPASSWD: .*/\1/p" "$sudoers" | head -n 1)"
    if [[ -n "$value" ]]; then
      apply_saved_option "$sudoers" 0 deploy_user "$value" derived
    elif grep -q "ALL=($RUNNER_USER)" "$sudoers"; then
      apply_saved_option "$sudoers" 0 deploy 0 derived # an install without the deploy rule
    fi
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
  orchestrator_user deploy_user deploy_home project remote_url admin_remote_url deploy docker docker_data_dir
  runner_memory install_claude extra_packages prefix bin_dir etc_dir state_dir runner_root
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

# Admin repo mode with a local hub (the checkout's origin is a bare repo on this machine): a bundle of all of
# it, since nothing else holds a copy of the backlog and specs.
backup_admin_hub() {
  local project="$1" dest="$2" origin
  origin="$(as_orchestrator git -C "$project" config --get remote.origin.url 2>/dev/null || true)"
  origin="${origin#file://}"
  [[ "$origin" == /* && -d "$origin" ]] || return 0
  [[ "$(as_orchestrator git -C "$origin" rev-parse --is-bare-repository 2>/dev/null)" == "true" ]] || return 0
  as_orchestrator git -C "$origin" bundle create -q "$dest" --all
  log "backup: admin hub $origin -> $(basename "$dest")"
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
  backup_admin_hub "$project" "$BACKUP_DIR/admin-hub.bundle"
  if [[ -f "$CONFIG_DIR/install.conf" ]]; then
    as_orchestrator tee "$BACKUP_DIR/install.conf" <"$CONFIG_DIR/install.conf" >/dev/null
  fi
  printf 'project=%s\nold_kit_commit=%s\nnew_kit_commit=%s\ncreated=%s\n' "$project" "$SAVED_KIT_COMMIT" \
    "$new_commit" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" | as_orchestrator tee "$BACKUP_DIR/kit.txt" >/dev/null
  log "backup: $BACKUP_DIR ($(du -sh "$BACKUP_DIR" | cut -f1))"
}

# --------------------------------------------------------------------------------------------------
# install.sh --update: pause, back up, --system with the saved options, kit files, validate, resume
# --------------------------------------------------------------------------------------------------

readonly UPDATE_PAUSE_NOTE="paused by install.sh --update"
# cron's `flock -n .agents/state/lock`, the orchestrator's own lock and the release/build/deploy lock.
readonly PIPELINE_LOCKS=(lock orchestrator.lock release.lock)

UPDATE_STAGE="plan"
NEW_KIT_COMMIT="unknown"
WAS_PAUSED=0
PAUSED_BY_UPDATE=0
BACKUP_DIR=""
PROJECT_CHANGES=""
VALIDATE_OK=0

args_contain() {
  local wanted="$1"
  shift
  while (($# > 0)); do
    [[ "$1" != "$wanted" ]] || return 0
    shift
  done
  return 1
}

# 90, 90s, 30m, 2h -> seconds.
parse_duration() {
  [[ "$1" =~ ^([0-9]+)([smh]?)$ ]] || return 1
  case "${BASH_REMATCH[2]}" in
    h) printf '%s' $((BASH_REMATCH[1] * 3600)) ;;
    m) printf '%s' $((BASH_REMATCH[1] * 60)) ;;
    *) printf '%s' "${BASH_REMATCH[1]}" ;;
  esac
}

short_commit() {
  local commit="$1"
  [[ "$commit" != unknown ]] || { printf 'unknown'; return 0; }
  if [[ "$commit" == *-dirty ]]; then
    printf '%.12s-dirty' "$commit"
  else
    printf '%.12s' "$commit"
  fi
}

check_kit_checkout() {
  if [[ "$NEW_KIT_COMMIT" == unknown ]]; then
    warn "$KIT_DIR is not a git checkout: the installed version cannot be recorded"
  elif [[ "$NEW_KIT_COMMIT" == *-dirty ]]; then
    [[ "$ALLOW_DIRTY" -eq 1 ]] \
      || die "$KIT_DIR has uncommitted changes (git status): commit or stash them, or pass --allow-dirty"
    warn "installing uncommitted changes from $KIT_DIR (--allow-dirty)"
  fi
}

# The old commit, when the checkout still knows it.
known_old_commit() {
  local old="${SAVED_KIT_COMMIT%-dirty}"
  [[ "$old" != unknown ]] && kit_git cat-file -e "$old^{commit}" 2>/dev/null && printf '%s' "$old"
}

print_update_plan() {
  local key value old new="${NEW_KIT_COMMIT%-dirty}"
  old="$(known_old_commit || true)"
  log "agent-kit update"
  log "  kit:      $KIT_DIR"
  log "  version:  $(short_commit "$SAVED_KIT_COMMIT") -> $(short_commit "$NEW_KIT_COMMIT")"
  if [[ -n "$old" && "$new" != unknown ]]; then
    if [[ "$old" == "$new" ]]; then
      log "  changes:  none since the last install (same commit)"
    else
      log "  changes:"
      kit_git log --oneline --no-decorate -n 30 "$old..$new" | sed 's/^/    /'
    fi
  fi
  log "  options:  (saved in $CONFIG_DIR/install.conf; options on the command line replace them)"
  for key in "${SHOWN_OPTIONS[@]}"; do
    value="$(option_value "$key")"
    printf '    %-18s %-44s %s\n' "$key" "${value:-<none>}" "(${OPTION_SOURCE[$key]:-default})"
  done
  log "  project:  $PROJECT (files updated as $ORCH_USER)"
  log "  backup:   $(user_home "$ORCH_USER")/agentkit-backups/$(basename "$PROJECT")-<UTC time>/"
  log "  steps:"
  log "    1. pause the pipeline and wait up to ${WAIT_SECONDS}s for a running orchestrator"
  log "    2. back up .agents/state and the kit's project files"
  log "    3. install.sh --system with the options above"
  log "    4. replace the kit's own project files (agents, skills, .agents/kit), left uncommitted"
  log "    5. agentkit-validate; resume the pipeline unless something needs your attention"
  if [[ "$DERIVED_OPTIONS" -eq 1 ]]; then
    warn "no $CONFIG_DIR/install.conf yet: the values marked 'derived' were read from the earlier install."
    warn "  Check them; anything missing or wrong can be given as an option (it is saved for the next update)."
  fi
}

confirm_update() {
  local answer=""
  [[ "$ASSUME_YES" -eq 0 ]] || return 0
  [[ -t 0 ]] || die "stdin is not a terminal: re-run with --yes to update (--dry-run only shows the plan)"
  read -r -p "Update now? [y/N] " answer
  [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]] || die "aborted; nothing was changed"
}

pause_pipeline() {
  local state="$PROJECT/.agents/state"
  as_orchestrator mkdir -p "$state"
  if [[ -e "$state/paused" ]]; then
    if [[ "$(cat "$state/paused")" == "$UPDATE_PAUSE_NOTE" ]]; then
      PAUSED_BY_UPDATE=1
      log "pipeline: still paused by an earlier install.sh --update"
    else
      WAS_PAUSED=1
      log "pipeline: already paused (it stays paused after the update)"
    fi
    return 0
  fi
  printf '%s\n' "$UPDATE_PAUSE_NOTE" | as_orchestrator tee "$state/paused" >/dev/null
  PAUSED_BY_UPDATE=1
  log "pipeline: paused ($state/paused)"
}

# Holds the pipeline's locks until install.sh exits, so no run starts during the update.
wait_for_pipeline() {
  local state="$PROJECT/.agents/state" name lock fd
  for name in "${PIPELINE_LOCKS[@]}"; do
    lock="$state/$name"
    as_orchestrator touch "$lock"
    exec {fd}<"$lock"
    if ! flock -n "$fd"; then
      log "waiting up to ${WAIT_SECONDS}s for the running orchestrator to finish ($lock)..."
      flock -w "$WAIT_SECONDS" "$fd" \
        || die "the pipeline is still busy after ${WAIT_SECONDS}s ($lock); re-run later or with a longer --wait"
    fi
  done
  log "pipeline: idle"
}

# The project part (install.sh with the given arguments) as the orchestrator, which may not be able to read
# this checkout: stage a copy.
run_project_part() {
  local stage status=0
  stage="$(mktemp -d)"
  cp -r "$KIT_DIR/agents" "$KIT_DIR/skills" "$KIT_DIR/settings" "$KIT_DIR/templates" "$KIT_DIR/scripts" "$stage/"
  cp "$KIT_DIR/install.sh" "$stage/"
  chmod -R u=rwX,go=rX "$stage"
  as_orchestrator bash "$stage/install.sh" "$@" || status=$?
  rm -rf "$stage"
  return "$status"
}

update_project_files() {
  local out
  out="$(mktemp)"
  log ""
  log "== project files: $PROJECT"
  if ! run_project_part --update-files "$PROJECT" | tee "$out"; then
    rm -f "$out"
    die "updating the project files failed"
  fi
  PROJECT_CHANGES="$(sed -n 's/^changed: \([0-9][0-9]*\) files$/\1/p' "$out" | tail -n 1)"
  rm -f "$out"
  [[ -n "$PROJECT_CHANGES" ]] || die "could not read the number of changed project files"
}

validate_after_update() {
  local old
  log ""
  log "== validate"
  if as_orchestrator agentkit-validate --project "$PROJECT"; then VALIDATE_OK=1; else VALIDATE_OK=0; fi
  old="$(known_old_commit || true)"
  if [[ -z "$old" ]] || ! kit_git diff --quiet "$old" -- templates/profile.yaml; then
    log "The profile template changed (or the old version is unknown): look for new or renamed keys with"
    log "  git diff --no-index .agents/profile.yaml .agents/kit/templates/profile.yaml"
  fi
}

# Why the pipeline stays paused, one reason per line; nothing when it can run again.
#   pause_reasons <was paused> <validate ok> <changed project files>
pause_reasons() {
  if [[ "$1" -eq 1 ]]; then printf '%s\n' "it was paused before the update"; fi
  if [[ "$2" -ne 1 ]]; then printf '%s\n' "agentkit-validate failed"; fi
  if [[ "$3" -ne 0 ]]; then printf '%s\n' "$3 project files changed: the runner only sees them once they are pushed"; fi
  return 0
}

resume_pipeline() {
  local paused="$PROJECT/.agents/state/paused"
  if [[ -f "$paused" && "$(cat "$paused")" == "$UPDATE_PAUSE_NOTE" ]]; then
    as_orchestrator rm -f "$paused"
  fi
  log "pipeline: running again"
}

finish_update() {
  local reasons
  if [[ "$INTERACTIVE" -eq 1 && "$PROJECT_CHANGES" -ne 0 ]] && publish_project_files; then
    PROJECT_CHANGES=0
  fi
  reasons="$(pause_reasons "$WAS_PAUSED" "$VALIDATE_OK" "$PROJECT_CHANGES")"
  log ""
  if [[ -z "$reasons" ]]; then
    resume_pipeline
    log "Update done ($(short_commit "$NEW_KIT_COMMIT")). Backup: $BACKUP_DIR"
    return 0
  fi
  log "Update done ($(short_commit "$NEW_KIT_COMMIT")); the pipeline stays paused:"
  printf '%s\n' "$reasons" | sed 's/^/  - /'
  log "Next, as $ORCH_USER in $PROJECT:"
  if [[ "$COMMITTED_NOT_PUSHED" -eq 1 ]]; then
    log "  git push                            # or bring the commit to the default branch with a merge request"
  elif [[ "$PROJECT_CHANGES" -ne 0 ]]; then
    log "  git status --short && git diff      # review the updated kit files"
    log "  git add -A && git commit -m 'Update agent-kit to $(short_commit "$NEW_KIT_COMMIT")' && git push"
  fi
  if [[ "$VALIDATE_OK" -ne 1 ]]; then
    log "  agentkit-validate                   # fix what it reports"
  fi
  log "  agentctl unpause"
  log "Backup: $BACKUP_DIR"
}

update_exit() {
  local status=$? old
  [[ "$status" -ne 0 && "$UPDATE_STAGE" != done ]] || return 0
  warn "the update stopped during: $UPDATE_STAGE"
  if [[ "$PAUSED_BY_UPDATE" -eq 1 || "$WAS_PAUSED" -eq 1 ]]; then
    warn "  The pipeline stays paused. Fix the problem and re-run install.sh --update"
    warn "  (or, as $ORCH_USER in $PROJECT: agentctl unpause)."
  fi
  if [[ -n "$BACKUP_DIR" ]]; then
    old="$(short_commit "$SAVED_KIT_COMMIT")"
    warn "  Backup: $BACKUP_DIR. To roll back: check out the old kit commit ($old) in $KIT_DIR and"
    warn "  re-run install.sh --update, then, as $ORCH_USER, restore its state/ into $PROJECT/.agents/state"
    warn "  and unpack project-files.tar.gz into $PROJECT."
  fi
}

run_update() {
  [[ "$(id -u)" -eq 0 ]] || die "--update must run as root (sudo ./install.sh --update ...)"
  [[ -n "$PROJECT" ]] \
    || die "no project is known for this install: pass --project <path> --remote-url <git-url> (saved for the next update)"
  [[ -n "$REMOTE_URL" || "$DEPLOY" -eq 0 ]] \
    || die "no remote URL is known for the deploy user: pass --remote-url <git-url> (or --no-deploy)"
  [[ -d "$PROJECT" ]] || die "project path does not exist: $PROJECT"
  PROJECT="$(cd "$PROJECT" && pwd -P)"
  id -u "$ORCH_USER" >/dev/null 2>&1 \
    || die "orchestrator user $ORCH_USER does not exist; pass --orchestrator-user <user>"
  NEW_KIT_COMMIT="$(current_kit_commit)"
  check_kit_checkout
  print_update_plan
  if [[ "$DRY_RUN" -eq 1 ]]; then
    log ""
    log "dry run: nothing was changed"
    return 0
  fi
  confirm_update
  if [[ "$INTERACTIVE" -eq 1 ]]; then
    ASSUME_YES=1
    plan_steps
    check_publishable
  fi
  trap update_exit EXIT
  UPDATE_STAGE="pausing the pipeline"
  log ""
  step pause
  pause_pipeline
  wait_for_pipeline
  UPDATE_STAGE="backup"
  step backup
  create_backup "$PROJECT" "$(user_home "$ORCH_USER")/agentkit-backups" "$NEW_KIT_COMMIT"
  UPDATE_STAGE="system part"
  log ""
  log "== system part"
  system_install
  UPDATE_STAGE="project files"
  step files
  update_project_files
  UPDATE_STAGE="validation"
  step validate
  validate_after_update
  UPDATE_STAGE="done"
  finish_update
}

# shellcheck shell=bash
# Moving the runner root (the runner's home, clones, caches and temp files) to another place, usually a
# larger disk: install.sh --update --runner-root DIR. Sourced by install.sh; defines functions only.
#
# The old location becomes a root-owned symlink to the new one, because files in the runner's home hold
# absolute paths (the claude launcher, virtualenvs, git clones). agent-kit itself uses the new path only.
#
# Every step leaves a state from which the same command can go on:
#   1. copy OLD to NEW.agentkit-move (another file system), then rename OLD to OLD.agentkit-old;
#      or just rename OLD to NEW.agentkit-move (same file system)
#   2. link OLD -> NEW, rename NEW.agentkit-move to NEW
#   3. the runner's home in passwd, runner.yaml, layout.yaml; then delete OLD.agentkit-old

readonly MOVE_STAGING_SUFFIX=".agentkit-move"
readonly MOVE_ASIDE_SUFFIX=".agentkit-old"
readonly MOVE_STOP_TRIES=20
MOVE_SESSION_STOPPED=0
RUNNER_ROOT_ASKED="" # the --runner-root given, if the runner root became a directory in it

# The runner root of the existing install; empty without one.
installed_runner_root() {
  [[ ! -f "$CONFIG_DIR/layout.yaml" ]] || yaml_value runner_root "$CONFIG_DIR/layout.yaml"
}

runner_move_needed() {
  local old
  old="$(installed_runner_root)"
  [[ -n "$old" && "$old" != "$RUNNER_ROOT" ]] && id -u "$RUNNER_USER" >/dev/null 2>&1
}

root_only_dir() {
  [[ -d "$1" && ! -L "$1" && "$(stat -c %u "$1")" == 0 && $((8#$(stat -c %a "$1") & 8#022)) -eq 0 ]]
}

# A directory that may become root's: no mount point, and nothing in it but the runner root (also half moved).
holds_only_runner_root() {
  local dir="$1" name entries entry
  name="$(basename "$RUNNER_ROOT")"
  [[ -d "$dir" && ! -L "$dir" && -z "$(mounts_in "$(readlink -f "$dir")")" ]] || return 1
  entries="$(ls -A "$dir" 2>/dev/null)" || return 1
  while IFS= read -r entry; do
    case "$entry" in
      "" | "$name" | "$name$MOVE_STAGING_SUFFIX" | "$name$MOVE_ASIDE_SUFFIX") ;;
      *) return 1 ;;
    esac
  done <<<"$entries"
}

# The parent of the runner root must be root's. If the parent of a new --runner-root DIR is not and is used for
# other things too (the top of a data disk, a home directory), DIR becomes that parent: the runner root is
# DIR/runner. The same DIR gives the same result when the command is run again.
choose_runner_root() {
  local parent
  [[ "$RUNNER_ROOT" != "$(installed_runner_root)" ]] || return 0
  parent="$(dirname "$RUNNER_ROOT")"
  [[ -d "$parent" && ! -L "$parent" ]] || return 0
  root_only_dir "$parent" || holds_only_runner_root "$parent" && return 0
  RUNNER_ROOT_ASKED="$RUNNER_ROOT"
  RUNNER_ROOT="$RUNNER_ROOT/runner"
}

nearest_existing_dir() {
  local dir="$1"
  while [[ ! -d "$dir" ]]; do dir="$(dirname "$dir")"; done
  printf '%s' "$dir"
}

same_filesystem() { [[ "$(stat -c %d "$1")" == "$(stat -c %d "$(nearest_existing_dir "$2")")" ]]; }

# Files may vanish while du reads a running install: that is no error.
used_bytes() { { du -s -B1 "$1" 2>/dev/null || true; } | cut -f1; }
free_bytes() { df -B1 --output=avail "$(nearest_existing_dir "$1")" | tail -n 1 | tr -d ' '; }
human_bytes() { numfmt --to=iec "$1"; }

# Mount points at or below a directory, one per line.
mounts_in() { awk -v dir="$1" '$5 == dir || index($5, dir "/") == 1 { print $5 }' /proc/self/mountinfo; }

# OLD is still the real directory (nothing was moved yet), and NEW can take it. Changes nothing.
check_move_target() {
  local old="$1" new="$2" mounts used free
  [[ "$new/" != "$old/"* && "$old/" != "$new/"* ]] \
    || die "cannot move the runner root from $old to $new: one is inside the other"
  mounts="$(mounts_in "$old")"
  [[ -z "$mounts" ]] || die "cannot move the runner root $old: something is mounted there ($(tr '\n' ' ' <<<"$mounts"))"
  [[ -z "$(mounts_in "$new")" ]] || die "$new is a mount point; use a directory below it, e.g. $new/agentkit"
  if [[ -L "$new" ]]; then
    # the link an earlier move left there: moving back replaces it
    [[ "$(readlink -f "$new")" == "$(readlink -f "$old")" ]] || die "$new is a symlink; use a real path"
  elif [[ -e "$new" ]]; then
    [[ -d "$new" && -z "$(ls -A "$new")" ]] || die "$new exists and is not an empty directory; use a new one"
  fi
  same_filesystem "$old" "$new" && return 0
  used="$(used_bytes "$old")"
  free="$(free_bytes "$new")"
  ((used < free)) \
    || die "not enough space for the runner root in $new: $(human_bytes "$used") needed, $(human_bytes "$free") free"
}

# What the users and the runner's programs need from the new place. Changes nothing.
check_move_access() {
  local dir user parent
  parent="$(dirname "$RUNNER_ROOT")"
  check_runner_root_parent
  # A parent that is not root's yet gets its mode later: what counts is the way to it.
  [[ ! -d "$parent" ]] || root_only_dir "$parent" || parent="$(dirname "$parent")"
  dir="$(nearest_existing_dir "$parent")"
  for user in "$RUNNER_USER" "$ORCH_USER"; do
    runuser -u "$user" -- test -x "$dir" || die "$user cannot enter $dir, so $RUNNER_ROOT would not be usable"
  done
  [[ ",$(findmnt -n -o OPTIONS -T "$dir")," != *,noexec,* ]] \
    || die "the file system of $dir is mounted noexec: builds and tests could not run in $RUNNER_ROOT"
}

# Before anything is paused or changed (also for --dry-run).
plan_runner_move() {
  local old
  runner_move_needed || return 0
  old="$(installed_runner_root)"
  check_move_access
  [[ -z "$RUNNER_ROOT_ASKED" ]] \
    || log "  note:     $(dirname "$RUNNER_ROOT_ASKED") is not root's, so $RUNNER_ROOT_ASKED will be, with the runner root in it"
  if [[ -d "$old" && ! -L "$old" ]]; then
    check_move_target "$old" "$RUNNER_ROOT"
    log "  move:     runner root $old ($(human_bytes "$(used_bytes "$old")")) -> $RUNNER_ROOT" \
      "($(human_bytes "$(free_bytes "$RUNNER_ROOT")") free)"
    log "            the runner's Docker and services stop meanwhile; $old becomes a link"
  else
    log "  move:     runner root $old -> $RUNNER_ROOT (finishes an interrupted move)"
  fi
}

runner_processes() { find /proc -maxdepth 1 -name '[0-9]*' -user "$RUNNER_USER" -printf '%f\n' 2>/dev/null || true; }

start_stopped_session() {
  [[ "$MOVE_SESSION_STOPPED" -eq 1 ]] || return 0
  MOVE_SESSION_STOPPED=0
  systemctl start "user@$(id -u "$RUNNER_USER").service" || warn "could not start the services of $RUNNER_USER again"
}

move_failed() {
  start_stopped_session
  die "$@"
}

# The runner's own services (Docker, the prune timer) are stopped. Anything else, such as an open
# `sudo -u agentkit-runner -i claude`, is the admin's to end.
stop_runner_session() {
  local unit pids i
  unit="user@$(id -u "$RUNNER_USER").service"
  if [[ -d /run/systemd/system ]] && systemctl is-active --quiet "$unit"; then
    log "stopping the services of $RUNNER_USER ($unit)"
    MOVE_SESSION_STOPPED=1
    systemctl stop "$unit" || move_failed "could not stop $unit"
  fi
  for ((i = 0; i < MOVE_STOP_TRIES; i++)); do
    pids="$(runner_processes)"
    [[ -n "$pids" ]] || return 0
    sleep 0.5
  done
  move_failed "$RUNNER_USER still runs processes (PIDs $(tr '\n' ' ' <<<"$pids")): end them, then re-run"
}

# Steps 1 and 2 of the header. Goes on after an interruption at any point.
move_runner_data() {
  local old="$1" new="$2"
  local staging="$new$MOVE_STAGING_SUFFIX" aside="$old$MOVE_ASIDE_SUFFIX"
  if [[ ! -e "$old" && ! -L "$old" && -d "$aside" ]]; then
    mv -T "$aside" "$old" || return 1
  fi
  if [[ -d "$old" && ! -L "$old" ]]; then
    [[ ! -e "$aside" ]] || { warn "$aside is in the way; remove it first"; return 1; }
    rm -rf "$staging" || return 1
    if same_filesystem "$old" "$new"; then
      mv -T "$old" "$staging" || return 1
    else
      log "copying $old to $new (this can take a while)"
      cp -a "$old" "$staging" || { rm -rf "$staging"; return 1; }
      mv -T "$old" "$aside" || return 1
    fi
  fi
  if [[ -d "$staging" ]]; then
    [[ -L "$old" ]] || ln -s "$new" "$old" || return 1
    [[ ! -L "$new" ]] || rm "$new" || return 1
    mv -T "$staging" "$new" || return 1
  fi
  [[ -d "$new" && ! -L "$new" ]] || { warn "neither $old nor $new holds the runner root"; return 1; }
}

# runner.yaml (what the orchestrator and the runner use) and layout.yaml name the new root right away: the
# install is consistent even if a later step of the update fails.
rewrite_runner_root() {
  local old="$1" new="$2" file tmp
  for file in "$CONFIG_DIR/runner.yaml" "$CONFIG_DIR/layout.yaml"; do
    [[ -f "$file" ]] || continue
    tmp="$(mktemp)"
    sed "s|^runner_root: .*|runner_root: $new|; s|^env_file: $old/|env_file: $new/|" "$file" >"$tmp"
    cat "$tmp" >"$file" # keeps owner and mode
    rm -f "$tmp"
  done
}

move_runner_root() {
  local old new="$RUNNER_ROOT"
  runner_move_needed || return 0
  old="$(installed_runner_root)"
  log "== runner root: $old -> $new"
  check_move_access
  stop_runner_session
  # Again, now that nothing writes there any more.
  if [[ -d "$old" && ! -L "$old" ]]; then
    (check_move_target "$old" "$new") || move_failed "the runner root stays in $old"
  fi
  (prepare_runner_root_parent) || move_failed "the runner root stays in $old"
  move_runner_data "$old" "$new" || move_failed "moving the runner root failed; fix the problem and re-run the same command"
  usermod -d "$new" "$RUNNER_USER" || move_failed "could not change the home of $RUNNER_USER to $new; re-run the same command"
  rewrite_runner_root "$old" "$new"
  rm -rf "$old$MOVE_ASIDE_SUFFIX" || warn "could not delete all of $old$MOVE_ASIDE_SUFFIX; delete it yourself"
  start_stopped_session
  log "runner root: now $new; $old is a link to it (files in there hold the old path)"
}

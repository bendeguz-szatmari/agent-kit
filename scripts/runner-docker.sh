# shellcheck shell=bash
# Rootless Docker for the runner user, part of `install.sh --system`. Sourced by install.sh (uses its
# log/warn/die, RUNNER_USER, RUNNER_ROOT, CONFIG_DIR and the RUNNER_DOCKER/DOCKER_DATA_DIR/RUNNER_MEMORY
# options); not meant to run on its own.
#
# The daemon belongs to agentkit-runner, never to the orchestrator: whoever reaches a Docker socket can do
# what its owner can, and the runner already runs every agent and all repository code. A rootless daemon
# gives containers nothing beyond the runner's own files.

readonly SUBID_COUNT=65536
readonly SUBID_MIN_START=100000
readonly DOCKER_PRUNE_UNIT="agentkit-docker-prune"
readonly DOCKER_WAIT_TRIES=60
RUNNER_ENV_FILE="" # set by setup_runner_docker; write_runner_config names it in runner.yaml

valid_memory_limit() { [[ "$1" =~ ^([1-9][0-9]*[KMGT]?|[1-9][0-9]?%|100%|infinity)$ ]]; }

# First start of a free block of SUBID_COUNT ids above every range in the given subuid/subgid files.
next_subid_start() {
  local file name start count end next="$SUBID_MIN_START"
  for file in "$@"; do
    [[ -r "$file" ]] || continue
    while IFS=: read -r name start count; do
      [[ "$name" =~ ^[^#] && "$start" =~ ^[0-9]+$ && "$count" =~ ^[0-9]+$ ]] || continue
      end=$((start + count))
      ((end > next)) && next="$end"
    done <"$file"
  done
  printf '%s' "$next"
}

has_subid_range() { [[ -r "$2" ]] && grep -q "^$1:" "$2"; }

ensure_subid_ranges() {
  local start
  if has_subid_range "$RUNNER_USER" /etc/subuid && has_subid_range "$RUNNER_USER" /etc/subgid; then
    log "subuid/subgid: $RUNNER_USER already has a range"
    return
  fi
  start="$(next_subid_start /etc/subuid /etc/subgid)"
  has_subid_range "$RUNNER_USER" /etc/subuid \
    || usermod --add-subuids "$start-$((start + SUBID_COUNT - 1))" "$RUNNER_USER"
  has_subid_range "$RUNNER_USER" /etc/subgid \
    || usermod --add-subgids "$start-$((start + SUBID_COUNT - 1))" "$RUNNER_USER"
  log "subuid/subgid: $RUNNER_USER gets $start-$((start + SUBID_COUNT - 1))"
}

runner_uid() { id -u "$RUNNER_USER"; }
runner_runtime_dir() { printf '/run/user/%s' "$(runner_uid)"; }
runner_docker_host() { printf 'unix://%s/docker.sock' "$(runner_runtime_dir)"; }

# A login-like environment for the runner's user services (systemctl --user, docker).
as_runner() {
  local run
  run="$(runner_runtime_dir)"
  runuser -u "$RUNNER_USER" -- env -i HOME="$RUNNER_ROOT" USER="$RUNNER_USER" LOGNAME="$RUNNER_USER" \
    PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin XDG_RUNTIME_DIR="$run" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=$run/bus" DOCKER_HOST="unix://$run/docker.sock" "$@"
}

# Everything the runner starts, containers included, shares one memory limit.
write_runner_slice() {
  local dir file tmp
  dir="/etc/systemd/system/user-$(runner_uid).slice.d"
  file="$dir/agentkit.conf"
  tmp="$(mktemp)"
  printf '# Written by agent-kit install.sh (--runner-memory).\n[Slice]\nMemoryMax=%s\n' "$RUNNER_MEMORY" >"$tmp"
  install -d -o root -g root -m 0755 "$dir"
  if [[ -f "$file" ]] && cmp -s "$tmp" "$file"; then
    rm -f "$tmp"
  else
    install -o root -g root -m 0644 "$tmp" "$file"
    rm -f "$tmp"
    systemctl daemon-reload
  fi
  log "memory limit for $RUNNER_USER and its containers: $RUNNER_MEMORY ($file)"
}

start_runner_session() {
  local run i
  run="$(runner_runtime_dir)"
  loginctl enable-linger "$RUNNER_USER"
  systemctl start "user@$(runner_uid).service"
  for ((i = 0; i < DOCKER_WAIT_TRIES; i++)); do
    [[ -S "$run/bus" ]] && break
    sleep 0.5
  done
  [[ -S "$run/bus" ]] || die "no user D-Bus session for $RUNNER_USER at $run/bus (is dbus-user-session installed?)"
  log "user session: $RUNNER_USER lingers (its services run without a login)"
}

# Never hand over a directory that already holds someone else's files.
prepare_docker_data_dir() {
  local owner
  [[ -n "$DOCKER_DATA_DIR" ]] || return 0
  if [[ -e "$DOCKER_DATA_DIR" ]]; then
    [[ -d "$DOCKER_DATA_DIR" && ! -L "$DOCKER_DATA_DIR" ]] || die "--docker-data-dir $DOCKER_DATA_DIR is not a directory"
    owner="$(stat -c '%U' "$DOCKER_DATA_DIR")"
    if [[ "$owner" != "$RUNNER_USER" ]] && [[ -n "$(ls -A "$DOCKER_DATA_DIR")" ]]; then
      die "--docker-data-dir $DOCKER_DATA_DIR is not empty and belongs to $owner; use a new directory"
    fi
  fi
  install -d -o "$RUNNER_USER" -g "$(id -gn "$RUNNER_USER")" -m 0710 "$DOCKER_DATA_DIR"
  log "Docker data for $RUNNER_USER: $DOCKER_DATA_DIR (owner $RUNNER_USER, 0710)"
}

# Returns 0 when daemon.json changed (the daemon must restart).
write_daemon_json() {
  local file="$RUNNER_ROOT/.config/docker/daemon.json"
  [[ -n "$DOCKER_DATA_DIR" ]] || return 1
  if as_runner test -e "$file"; then
    as_runner grep -qF "\"$DOCKER_DATA_DIR\"" "$file" && return 1
    warn "$file exists without data-root $DOCKER_DATA_DIR; left as it is (set \"data-root\" there yourself)"
    return 1
  fi
  as_runner mkdir -p "$RUNNER_ROOT/.config/docker"
  printf '{\n  "data-root": "%s"\n}\n' "$DOCKER_DATA_DIR" | as_runner tee "$file" >/dev/null
  return 0
}

wait_for_runner_docker() {
  local i
  for ((i = 0; i < DOCKER_WAIT_TRIES; i++)); do
    as_runner docker info >/dev/null 2>&1 && return 0
    sleep 0.5
  done
  die "the rootless Docker daemon of $RUNNER_USER does not answer;" \
    "see: sudo -u $RUNNER_USER XDG_RUNTIME_DIR=$(runner_runtime_dir) journalctl --user -u docker"
}

start_runner_daemon() {
  local changed="$1"
  if as_runner systemctl --user is-enabled docker.service >/dev/null 2>&1; then
    if [[ "$changed" -eq 1 ]]; then
      as_runner systemctl --user restart docker.service
    else
      as_runner systemctl --user start docker.service
    fi
  else
    as_runner dockerd-rootless-setuptool.sh install
  fi
  wait_for_runner_docker
  grep -q rootless < <(as_runner docker info --format '{{.SecurityOptions}}') \
    || die "the Docker daemon at $(runner_docker_host) is not rootless"
  log "rootless Docker: $(runner_docker_host) (data root $(as_runner docker info --format '{{.DockerRootDir}}'))"
}

# Old containers, images and build cache would fill the disk: a daily user timer prunes what is unused.
install_prune_timer() {
  local dir="$RUNNER_ROOT/.config/systemd/user"
  as_runner mkdir -p "$dir"
  as_runner tee "$dir/$DOCKER_PRUNE_UNIT.service" >/dev/null <<EOF
# Written by agent-kit install.sh.
[Unit]
Description=Remove unused Docker containers, images and build cache of $RUNNER_USER
After=docker.service

[Service]
Type=oneshot
Environment=DOCKER_HOST=unix://%t/docker.sock
ExecStart=/usr/bin/docker container prune -f --filter until=24h
ExecStart=/usr/bin/docker image prune -af --filter until=168h
ExecStart=/usr/bin/docker builder prune -f --filter until=168h
ExecStart=/usr/bin/docker volume prune -f
EOF
  as_runner tee "$dir/$DOCKER_PRUNE_UNIT.timer" >/dev/null <<EOF
# Written by agent-kit install.sh.
[Unit]
Description=Daily cleanup of $RUNNER_USER's Docker

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
  as_runner systemctl --user daemon-reload
  as_runner systemctl --user enable --now "$DOCKER_PRUNE_UNIT.timer" >/dev/null 2>&1
  log "cleanup: $DOCKER_PRUNE_UNIT.timer (daily; containers after 1 day, unused images and build cache after 7)"
}

existing_runner_env_file() {
  [[ -f "$CONFIG_DIR/runner.yaml" ]] || return 0
  sed -n 's/^env_file: *//p' "$CONFIG_DIR/runner.yaml" | head -n 1
}

# DOCKER_HOST goes into the runner's env_file, which runner-exec passes to every agent and gate step.
# An env_file named in runner.yaml already (API-key users) is reused.
set_runner_docker_host() {
  local file host
  file="$(existing_runner_env_file)"
  [[ -n "$file" ]] || file="$RUNNER_ROOT/runner.env"
  host="$(runner_docker_host)"
  as_runner sh -c 'umask 077 && touch "$1" && chmod 0600 "$1"' sh "$file"
  if as_runner grep -q '^DOCKER_HOST=' "$file"; then
    as_runner grep -qxF "DOCKER_HOST=$host" "$file" || warn "$file sets another DOCKER_HOST; left as it is"
  else
    printf 'DOCKER_HOST=%s\n' "$host" | as_runner tee -a "$file" >/dev/null
  fi
  RUNNER_ENV_FILE="$file"
  log "env file: $file (owner $RUNNER_USER, 0600) sets DOCKER_HOST for agents and the gate"
}

setup_runner_docker() {
  local changed=0
  if [[ "$RUNNER_DOCKER" -eq 0 ]]; then
    log "rootless Docker: skipped (--no-docker)"
    return
  fi
  if [[ ! -d /run/systemd/system ]]; then
    warn "rootless Docker skipped: systemd is not running here (it keeps the runner's daemon alive);"
    warn "  projects whose tests start containers will fail in the gate. Pass --no-docker to silence this."
    RUNNER_DOCKER=0
    return
  fi
  command -v "$ROOTLESS_TOOL" >/dev/null 2>&1 || die "$ROOTLESS_TOOL not found (Docker's rootless extras)"
  ensure_subid_ranges
  write_runner_slice
  start_runner_session
  prepare_docker_data_dir
  write_daemon_json && changed=1
  start_runner_daemon "$changed"
  install_prune_timer
  set_runner_docker_host
}

# After write_runner_config: the same checks an admin runs by hand (scripts/runner-docker-check.sh).
check_runner_docker() {
  [[ "$RUNNER_DOCKER" -eq 1 ]] || return 0
  log "checking the runner's Docker (scripts/runner-docker-check.sh):"
  bash "$KIT_DIR/scripts/runner-docker-check.sh" --etc-dir "$CONFIG_DIR" \
    || die "rootless Docker for $RUNNER_USER does not work (see above); fix it or re-run with --no-docker"
}

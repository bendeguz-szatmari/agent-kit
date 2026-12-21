#!/usr/bin/env bash
# Checks that the runner user's rootless Docker works the way the gate and Testcontainers use it:
# the env_file from runner.yaml sets DOCKER_HOST, the daemon answers and is rootless, a project folder can
# be mounted, the socket can be passed into a container (Testcontainers' Ryuk), and a published port can be
# reached from the host. Changes nothing; removes its test folder and container.
#
#   sudo scripts/runner-docker-check.sh [--etc-dir /etc/agentkit]
#
# install.sh --system runs it at the end. Exit 0 = every check passed.
set -euo pipefail

ETC_DIR="/etc/agentkit"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --etc-dir) ETC_DIR="${2:?--etc-dir needs a value}"; shift ;;
    -h | --help) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
  shift
done
[[ "$(id -u)" -eq 0 ]] || { echo "run as root (sudo $0)" >&2; exit 2; }

config="$ETC_DIR/runner.yaml"
[[ -r "$config" ]] || { echo "FAIL  $config not found (install.sh --system writes it)" >&2; exit 1; }
value() { sed -n "s/^$1: *//p" "$config" | head -n 1; }
runner="$(value runner_user)"
home="$(value runner_root)"
env_file="$(value env_file)"
[[ -n "$runner" && -n "$home" ]] || { echo "FAIL  $config names no runner_user/runner_root" >&2; exit 1; }
[[ -n "$env_file" ]] || { echo "FAIL  $config names no env_file (rootless Docker not set up?)" >&2; exit 1; }
run="/run/user/$(id -u "$runner")"

runuser -u "$runner" -- env -i HOME="$home" USER="$runner" LOGNAME="$runner" \
  PATH=/usr/local/bin:/usr/bin:/bin XDG_RUNTIME_DIR="$run" ENV_FILE="$env_file" bash -s <<'EOF'
set -uo pipefail
cd "$HOME"
fail=0
pass() { echo "PASS  $1"; }
bad() { echo "FAIL  $1"; fail=1; }

if [[ -r "$ENV_FILE" ]]; then
  set -a; . "$ENV_FILE"; set +a
  pass "env file readable ($ENV_FILE)"
else
  echo "FAIL  env file $ENV_FILE not readable by $USER"; exit 1
fi
case "${DOCKER_HOST:-}" in
  unix://*) pass "DOCKER_HOST=$DOCKER_HOST" ;;
  *) echo "FAIL  the env file sets no unix:// DOCKER_HOST"; exit 1 ;;
esac
sock="${DOCKER_HOST#unix://}"

if ! docker info >/dev/null 2>&1; then
  echo "FAIL  the Docker daemon does not answer at $sock"
  echo "      see: systemctl --user status docker; journalctl --user -u docker (as $USER, with XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR)"
  exit 1
fi
pass "daemon answers"
case "$(docker info --format '{{.SecurityOptions}}')" in
  *rootless*) pass "daemon is rootless" ;;
  *) bad "daemon is NOT rootless" ;;
esac
echo "      data root: $(docker info --format '{{.DockerRootDir}}')"

for image in alpine nginx:alpine; do
  docker pull -q "$image" >/dev/null || bad "pull $image"
done

work="$(mktemp -d "$HOME/dockercheck.XXXXXX")"
trap 'rm -rf "$work"; docker rm -f agentkit-portcheck >/dev/null 2>&1 || true' EXIT
echo ok >"$work/f"
out="$(docker run --rm -v "$work":/w alpine cat /w/f 2>&1)"
if [[ "$out" == ok ]]; then
  pass "a project folder can be mounted"
else
  bad "a project folder can be mounted"
  printf '%s\n' "$out" | sed 's/^/      /'
fi

if docker run --rm -v "$sock":/var/run/docker.sock alpine test -S /var/run/docker.sock; then
  pass "the socket can be passed into a container (Testcontainers' Ryuk)"
else
  bad "the socket can be passed into a container (Testcontainers' Ryuk)"
  echo "      Testcontainers: set TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=$sock in the env file"
fi

if docker run -d --rm --name agentkit-portcheck -p 127.0.0.1::80 nginx:alpine >/dev/null 2>&1; then
  port="$(docker port agentkit-portcheck 80/tcp | head -n 1 | sed 's/.*://')"
  reached=1
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then reached=0; break; fi
    sleep 1
  done
  if [[ $reached -eq 0 ]]; then pass "a published port is reachable from the host"; else bad "a published port is reachable from the host"; fi
else
  bad "a container with a published port starts"
fi

echo
if [[ $fail -eq 0 ]]; then echo "All checks passed."; else echo "Some checks failed."; fi
exit $fail
EOF

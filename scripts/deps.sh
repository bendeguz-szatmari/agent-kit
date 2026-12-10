# shellcheck shell=bash
# Prerequisites for `install.sh --system`: plan what is missing, then install it. Sourced by install.sh
# (uses its log/warn/die and layout variables); not meant to run on its own.
#
# Pinned versions. To bump one, change it here and nothing else:
#   - uv: set UV_VERSION and replace every UV_SHA256 entry with the value from the release's
#     uv-<target>.tar.gz.sha256 file (https://github.com/astral-sh/uv/releases/tag/<version>).
#     The checksums are part of the script on purpose: never verify against a file fetched at install time.
#   - ansible-core / ansible-lint: PyPI versions installed into the tools venv (<prefix>-tools).
readonly UV_VERSION="0.13.9"
declare -Ar UV_SHA256=(
  [x86_64-unknown-linux-gnu]="a7fbaff2b9a271d85c1bdb540941090fd1ce011797b4abeb48e4dcd39c2471d5"
  [x86_64-unknown-linux-musl]="58ccf5f1792b8a5a88d01bc910ea131a8b3db4a319a17ad5fad75e0845a3e271"
  [aarch64-unknown-linux-gnu]="0797542018e541a9288855df555c8077eed06f7a47d206362030480e8ecc9f3d"
  [aarch64-unknown-linux-musl]="37fbb7c5bc66cf99c12aa881949d216181e201dec449772c4329e56487d61179"
)
readonly ANSIBLE_CORE_VERSION="2.16.20"
readonly ANSIBLE_LINT_VERSION="26.11.0"
readonly MIN_ANSIBLE_CORE="2.16"
readonly MANAGED_PYTHON="3.12"
# ansible-core 2.16 supports controller Python 3.10-3.12; a newer system Python gets a managed 3.12 instead.
readonly TOOLS_PYTHON_MAX_MINOR=12
readonly ANY_PYTHON_MINOR=99
readonly ANSIBLE_COMMANDS=(ansible ansible-playbook ansible-vault ansible-galaxy ansible-config)
readonly CLAUDE_INSTALLER_URL="https://claude.ai/install.sh"
readonly CA_BUNDLES=(/etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/ca-bundle.pem)
# command:package key (package keys are translated per package manager by distro_package_name).
readonly REQUIRED_COMMANDS=(
  git:git jq:jq sudo:sudo visudo:sudo setfacl:acl getfacl:acl curl:curl tar:tar gzip:gzip
  runuser:util-linux useradd:shadow find:findutils
)

PKG_MANAGER=""
METADATA_REFRESHED=0
DEPS_MISSING=()  # human-readable, for messages
DEPS_PACKAGES=() # distro package names
DEPS_NOTES=()
DEPS_UV=0
DEPS_ANSIBLE="" # "", distro or venv
DEPS_LINT=0
DEPS_CLAUDE=0

valid_package_name() { [[ "$1" =~ ^[A-Za-z0-9.+:_-]+$ && "$1" != -* ]]; }

version_ge() { printf '%s\n%s\n' "$2" "$1" | sort -V -C; }

# The deploy user and the runner see only the sudo secure_path, so that is where tools must resolve.
has_command() { (PATH="$SAFE_PATH:/usr/local/sbin:/usr/sbin:/sbin" && command -v "$1" >/dev/null 2>&1); }

system_python_ok() {
  local max_minor="${1:-$ANY_PYTHON_MINOR}"
  /usr/bin/python3 -I -c "import sys; v = sys.version_info[:2]; sys.exit(0 if (3, $MIN_PYTHON_MINOR) <= v <= (3, $max_minor) else 1)" \
    2>/dev/null
}

locate_uv() {
  local candidate="${UV:-}"
  [[ -n "$candidate" ]] || candidate="$(command -v uv || true)"
  [[ -n "$candidate" ]] || candidate="$( (PATH="$SAFE_PATH" && command -v uv) || true)"
  if [[ -z "$candidate" && -n "${SUDO_USER:-}" ]]; then
    candidate="$(getent passwd "$SUDO_USER" | cut -d: -f6)/.local/bin/uv"
  fi
  [[ -n "$candidate" && -x "$candidate" ]] || return 1
  printf '%s' "$candidate"
}

find_uv() { locate_uv || die "uv not found (install it, or run with UV=/path/to/uv)"; }

# Create (or keep) a venv on /usr/bin/python3 if it is 3.11..3.<max_minor>, else on a uv-managed Python
# installed into $PYTHON_DIR (never under /root, which other users cannot read).
create_venv() {
  local dir="$1" max_minor="$2" cache="$3" uv
  uv="$(find_uv)"
  if system_python_ok "$max_minor"; then
    UV_CACHE_DIR="$cache" "$uv" venv --allow-existing --python /usr/bin/python3 "$dir"
    return
  fi
  local wanted="3.$MIN_PYTHON_MINOR or newer"
  [[ "$max_minor" == "$ANY_PYTHON_MINOR" ]] || wanted="3.$MIN_PYTHON_MINOR..3.$max_minor"
  log "$dir: /usr/bin/python3 is not $wanted; using a managed Python $MANAGED_PYTHON from $PYTHON_DIR"
  UV_CACHE_DIR="$cache" UV_PYTHON_INSTALL_DIR="$PYTHON_DIR" "$uv" python install --no-bin "$MANAGED_PYTHON"
  UV_CACHE_DIR="$cache" UV_PYTHON_INSTALL_DIR="$PYTHON_DIR" \
    "$uv" venv --allow-existing --python "$MANAGED_PYTHON" --python-preference only-managed "$dir"
}

secure_tree() {
  [[ -d "$1" ]] || return 0
  chown -R root:root "$1"
  chmod -R go-w "$1"
}

# --------------------------------------------------------------------------------------------------
# Distribution and package manager
# --------------------------------------------------------------------------------------------------

os_release_file() {
  # The override exists for tests of --print-deps; root always reads the real file.
  if [[ "$(id -u)" -ne 0 && -n "${AGENTKIT_OS_RELEASE:-}" ]]; then
    printf '%s' "$AGENTKIT_OS_RELEASE"
  else
    printf '/etc/os-release'
  fi
}

os_release_value() {
  local file
  file="$(os_release_file)"
  [[ -r "$file" ]] || return 0
  sed -n "s/^$1=//p" "$file" | head -n 1 | tr -d "\"'"
}

detect_package_manager() {
  local word
  # shellcheck disable=SC2046  # ID_LIKE is a space-separated list
  for word in $(os_release_value ID) $(os_release_value ID_LIKE); do
    case "$word" in
      debian | ubuntu) printf 'apt'; return ;;
      rhel | rocky | almalinux | centos | fedora) printf 'dnf'; return ;;
      opensuse* | sles | suse) printf 'zypper'; return ;;
      arch) printf 'pacman'; return ;;
    esac
  done
}

distro_package_name() {
  case "$PKG_MANAGER:$1" in
    apt:shadow) printf 'passwd' ;;
    dnf:shadow) printf 'shadow-utils' ;;
    pacman:python3) printf 'python' ;;
    *) printf '%s' "$1" ;;
  esac
}

package_installed() {
  case "$PKG_MANAGER" in
    apt) dpkg-query -W -f='${Status}' "$1" 2>/dev/null | grep -q 'install ok installed' ;;
    dnf | zypper) rpm -q --whatprovides "$1" >/dev/null 2>&1 ;;
    pacman) pacman -Q "$1" >/dev/null 2>&1 ;;
    *) return 1 ;;
  esac
}

refresh_package_metadata() {
  [[ "$(id -u)" -eq 0 && "$METADATA_REFRESHED" -eq 0 ]] || return 0
  METADATA_REFRESHED=1
  case "$PKG_MANAGER" in
    apt) apt-get update -q >/dev/null ;;
    zypper) zypper --non-interactive --quiet refresh ;;
    *) ;; # dnf refreshes on demand; pacman refreshes in its install command (-Syu)
  esac
}

# Upstream version (no epoch, no distro release) that the package manager would install, or nothing.
distro_candidate_version() {
  local raw=""
  case "$PKG_MANAGER" in
    apt) raw="$(apt-cache policy "$1" 2>/dev/null | sed -n 's/^ *Candidate: *//p' || true)" ;;
    dnf) raw="$(dnf -q repoquery --latest-limit 1 --qf '%{version}\n' "$1" 2>/dev/null | tail -n 1 || true)" ;;
    zypper) raw="$(zypper --non-interactive --no-refresh info "$1" 2>/dev/null | sed -n 's/^Version *: *//p' || true)" ;;
    pacman) raw="$(pacman -Si "$1" 2>/dev/null | sed -n 's/^Version *: *//p' || true)" ;;
  esac
  [[ "$raw" == "(none)" ]] && raw=""
  printf '%s' "$raw" | sed -e 's/^[0-9]*://' -e 's/[-+~].*//'
}

# --------------------------------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------------------------------

add_package() {
  local name existing
  name="$(distro_package_name "$1")"
  for existing in "${DEPS_PACKAGES[@]}"; do [[ "$existing" == "$name" ]] && return; done
  DEPS_PACKAGES+=("$name")
}

plan_base_packages() {
  local pair tool key bundle
  for pair in "${REQUIRED_COMMANDS[@]}"; do
    tool="${pair%%:*}"
    key="${pair#*:}"
    has_command "$tool" && continue
    DEPS_MISSING+=("$tool")
    add_package "$key"
  done
  for bundle in "${CA_BUNDLES[@]}"; do [[ -f "$bundle" ]] && return; done
  DEPS_MISSING+=("CA certificates")
  add_package ca-certificates
}

plan_python() {
  if [[ ! -x /usr/bin/python3 ]]; then
    DEPS_MISSING+=("python3")
    add_package python3
  elif ! system_python_ok; then
    DEPS_NOTES+=("/usr/bin/python3 is older than 3.$MIN_PYTHON_MINOR: uv installs a managed Python $MANAGED_PYTHON into $PYTHON_DIR")
  fi
}

plan_extra_packages() {
  local name
  for name in "${EXTRA_PACKAGES[@]}"; do
    package_installed "$name" && continue
    DEPS_MISSING+=("$name (--extra-packages)")
    add_package "$name"
  done
}

installed_ansible_version() {
  (PATH="$SAFE_PATH" && ansible-playbook --version) 2>/dev/null | sed -n '1s/.*\[core \([0-9][0-9.]*\)\].*/\1/p'
}

plan_ansible() {
  local current candidate=""
  current="$(installed_ansible_version || true)"
  [[ -n "$current" ]] && version_ge "$current" "$MIN_ANSIBLE_CORE" && return
  DEPS_MISSING+=("ansible-core >= $MIN_ANSIBLE_CORE (found: ${current:-none})")
  if [[ -n "$PKG_MANAGER" ]]; then
    refresh_package_metadata
    candidate="$(distro_candidate_version ansible-core)"
  fi
  if [[ -n "$candidate" ]] && version_ge "$candidate" "$MIN_ANSIBLE_CORE"; then
    DEPS_ANSIBLE="distro"
    add_package ansible-core
    return
  fi
  DEPS_ANSIBLE="venv"
  [[ -n "$candidate" || -z "$PKG_MANAGER" || "$(id -u)" -eq 0 ]] \
    || DEPS_NOTES+=("distro ansible-core version unknown without root (package lists not refreshed); the install run checks again")
}

runner_has_claude() {
  local home
  has_command claude && return 0
  id -u "$RUNNER_USER" >/dev/null 2>&1 || return 1
  home="$(getent passwd "$RUNNER_USER" | cut -d: -f6)"
  [[ -x "$home/.local/bin/claude" ]] && return 0
  [[ "$(id -u)" -eq 0 ]] || return 1
  runuser -u "$RUNNER_USER" -- bash -lc 'command -v claude' >/dev/null 2>&1
}

compute_dependency_plan() {
  PKG_MANAGER="$(detect_package_manager)"
  plan_base_packages
  plan_python
  plan_extra_packages
  plan_ansible
  if ! has_command ansible-lint; then
    DEPS_MISSING+=("ansible-lint")
    DEPS_LINT=1
  fi
  if ! locate_uv >/dev/null; then
    DEPS_MISSING+=("uv")
    DEPS_UV=1
  fi
  if [[ "$INSTALL_CLAUDE" -eq 1 ]] && ! runner_has_claude; then
    DEPS_MISSING+=("Claude Code for $RUNNER_USER (--install-claude)")
    DEPS_CLAUDE=1
  fi
}

plan_is_empty() {
  [[ ${#DEPS_PACKAGES[@]} -eq 0 && "$DEPS_UV" -eq 0 && -z "$DEPS_ANSIBLE" && "$DEPS_LINT" -eq 0 \
    && "$DEPS_CLAUDE" -eq 0 ]]
}

distro_label() { printf '%s' "$(os_release_value ID) ${PKG_MANAGER:-unsupported}"; }

print_plan() {
  local note links=""
  log "dependencies (distribution: $(distro_label)):"
  if plan_is_empty; then
    log "  nothing to install"
  else
    log "  will install:"
    [[ ${#DEPS_PACKAGES[@]} -eq 0 ]] || log "    distro packages (${PKG_MANAGER:-none}): ${DEPS_PACKAGES[*]}"
    [[ "$DEPS_UV" -eq 0 ]] || log "    uv $UV_VERSION (release tarball, pinned SHA-256) -> $BIN_DIR/uv, $BIN_DIR/uvx"
    if [[ "$DEPS_ANSIBLE" == "venv" || "$DEPS_LINT" -eq 1 ]]; then
      log "    tools venv $TOOLS_DIR: ansible-core $ANSIBLE_CORE_VERSION, ansible-lint $ANSIBLE_LINT_VERSION"
      [[ "$DEPS_ANSIBLE" == "venv" ]] && links="${ANSIBLE_COMMANDS[*]}"
      [[ "$DEPS_LINT" -eq 0 ]] || links="${links:+$links }ansible-lint"
      log "      linked into $BIN_DIR: $links"
    fi
    [[ "$DEPS_ANSIBLE" != "distro" ]] || log "    ansible-core from the distribution (>= $MIN_ANSIBLE_CORE)"
    [[ "$DEPS_CLAUDE" -eq 0 ]] || log "    Claude Code for $RUNNER_USER (official installer, run as $RUNNER_USER)"
  fi
  for note in "${DEPS_NOTES[@]}"; do log "  note: $note"; done
  if [[ -z "$PKG_MANAGER" && ${#DEPS_PACKAGES[@]} -gt 0 ]]; then
    log "  unsupported distribution: install these yourself: ${DEPS_MISSING[*]}"
  fi
}

# --print-deps: report only (no root needed, changes nothing).
print_dependency_plan() {
  compute_dependency_plan
  print_plan
}

confirm_plan() {
  local answer=""
  [[ "$ASSUME_YES" -eq 0 ]] || return 0
  [[ -t 0 ]] || die "prerequisites are missing and stdin is not a terminal: re-run with --yes to install them," \
    "or with --no-install-deps to only check"
  read -r -p "Install these prerequisites? [y/N] " answer
  [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]] || die "aborted; nothing was installed"
}

# --------------------------------------------------------------------------------------------------
# Install
# --------------------------------------------------------------------------------------------------

install_distro_packages() {
  [[ ${#DEPS_PACKAGES[@]} -gt 0 ]] || return 0
  refresh_package_metadata
  log "installing distro packages ($PKG_MANAGER): ${DEPS_PACKAGES[*]}"
  case "$PKG_MANAGER" in
    apt) DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends "${DEPS_PACKAGES[@]}" ;;
    dnf) dnf install -y -q "${DEPS_PACKAGES[@]}" ;;
    zypper) zypper --non-interactive install --no-recommends "${DEPS_PACKAGES[@]}" ;;
    pacman) pacman -Syu --needed --noconfirm "${DEPS_PACKAGES[@]}" ;;
    *) die "no supported package manager" ;;
  esac
  hash -r
}

# The distro's candidate version is only a hint: check what was actually installed.
verify_distro_ansible() {
  local version
  [[ "$DEPS_ANSIBLE" == "distro" ]] || return 0
  version="$(installed_ansible_version || true)"
  if [[ -n "$version" ]] && version_ge "$version" "$MIN_ANSIBLE_CORE"; then
    log "ansible-core $version (distribution package)"
    return
  fi
  warn "distribution ansible-core is ${version:-not usable}; installing ansible-core $ANSIBLE_CORE_VERSION into $TOOLS_DIR"
  DEPS_ANSIBLE="venv"
}

uv_target() {
  local arch libc="gnu"
  case "$(uname -m)" in
    x86_64 | amd64) arch="x86_64" ;;
    aarch64 | arm64) arch="aarch64" ;;
    *) die "no pinned uv build for $(uname -m); install uv yourself (or pass UV=/path/to/uv)" ;;
  esac
  if compgen -G '/lib/ld-musl-*' >/dev/null || ldd --version 2>&1 | grep -qi musl; then libc="musl"; fi
  printf '%s-unknown-linux-%s' "$arch" "$libc"
}

install_uv_release() {
  local target url tmp
  [[ "$DEPS_UV" -eq 1 ]] || return 0
  target="$(uv_target)"
  url="https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-$target.tar.gz"
  tmp="$(mktemp -d)"
  log "downloading uv $UV_VERSION ($target)"
  curl -fsSL --proto '=https' --tlsv1.2 -o "$tmp/uv.tar.gz" "$url" || { rm -rf "$tmp"; die "download failed: $url"; }
  printf '%s  %s\n' "${UV_SHA256[$target]}" "$tmp/uv.tar.gz" | sha256sum -c --quiet - \
    || { rm -rf "$tmp"; die "uv $UV_VERSION ($target): SHA-256 mismatch, refusing to install"; }
  tar -xzf "$tmp/uv.tar.gz" -C "$tmp"
  install -d -o root -g root -m 0755 "$BIN_DIR"
  install -o root -g root -m 0755 "$tmp/uv-$target/uv" "$tmp/uv-$target/uvx" "$BIN_DIR/"
  rm -rf "$tmp"
  UV="$BIN_DIR/uv"
  log "uv $UV_VERSION: $BIN_DIR/uv, $BIN_DIR/uvx (root:root 0755, SHA-256 verified)"
}

# Replace a missing file or a symlink, never a real file someone else installed.
link_tool() {
  local name="$1" link="$BIN_DIR/$1"
  [[ -x "$TOOLS_DIR/bin/$name" ]] || die "$name missing in $TOOLS_DIR"
  [[ ! -e "$link" || -L "$link" ]] || die "$link exists and is not a symlink; remove it or put $TOOLS_DIR/bin first"
  ln -sfn "$TOOLS_DIR/bin/$name" "$link"
}

install_tools_venv() {
  local cache name
  [[ "$DEPS_ANSIBLE" == "venv" || "$DEPS_LINT" -eq 1 ]] || return 0
  cache="$(mktemp -d)"
  create_venv "$TOOLS_DIR" "$TOOLS_PYTHON_MAX_MINOR" "$cache"
  UV_CACHE_DIR="$cache" "$(find_uv)" pip install --python "$TOOLS_DIR/bin/python" \
    "ansible-core==$ANSIBLE_CORE_VERSION" "ansible-lint==$ANSIBLE_LINT_VERSION"
  rm -rf "$cache"
  secure_tree "$TOOLS_DIR"
  secure_tree "$PYTHON_DIR"
  install -d -o root -g root -m 0755 "$BIN_DIR"
  if [[ "$DEPS_ANSIBLE" == "venv" ]]; then
    for name in "${ANSIBLE_COMMANDS[@]}"; do link_tool "$name"; done
  fi
  [[ "$DEPS_LINT" -eq 0 ]] || link_tool ansible-lint
  log "tools venv: $TOOLS_DIR (root-owned, read-only for others), linked into $BIN_DIR"
}

ensure_dependencies() {
  compute_dependency_plan
  if plan_is_empty; then
    print_plan
    return
  fi
  if [[ -z "$PKG_MANAGER" && ${#DEPS_PACKAGES[@]} -gt 0 ]]; then
    die "unsupported distribution ($(os_release_value ID); supported: Debian/Ubuntu, RHEL/Rocky/Alma/CentOS/Fedora," \
      "openSUSE/SLES, Arch). Install these yourself, then re-run: ${DEPS_MISSING[*]}"
  fi
  [[ "$NO_INSTALL_DEPS" -eq 0 ]] || die "missing prerequisites (--no-install-deps): ${DEPS_MISSING[*]}"
  print_plan
  confirm_plan
  install_distro_packages
  verify_distro_ansible
  install_uv_release
  install_tools_venv
}

# Runs after the runner user exists. Never as root: the official installer runs as the runner user.
install_claude_for_runner() {
  local home
  [[ "$DEPS_CLAUDE" -eq 1 ]] || return 0
  if runner_has_claude; then
    log "Claude Code: already available for $RUNNER_USER"
    return
  fi
  home="$(getent passwd "$RUNNER_USER" | cut -d: -f6)"
  log "installing Claude Code for $RUNNER_USER (official installer, as $RUNNER_USER)"
  runuser -u "$RUNNER_USER" -- env HOME="$home" bash -c "cd \"\$HOME\" && curl -fsSL $CLAUDE_INSTALLER_URL | bash" \
    || die "the Claude Code installer failed; run it yourself as $RUNNER_USER: curl -fsSL $CLAUDE_INSTALLER_URL | bash"
  log "Claude Code installed for $RUNNER_USER. Log in once: sudo -u $RUNNER_USER -i claude"
}

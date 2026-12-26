# shellcheck shell=bash
# Interactive install and upgrade: `sudo ./install.sh` without other arguments, on a terminal.
#
# Sourced by install.sh after deps.sh, runner-docker.sh, update.sh and projects.sh; uses their globals and helpers. It only
# asks questions and sets the same options the flags set; the work is done by system_install, run_update and
# the project part. Defines functions only.

INTERACTIVE=0
# What the user is told when input ends in the middle of a question.
ABORT_NOTE="nothing was changed"
# 1: the end of input counts as pressing Enter (for the questions after a finished update).
EOF_IS_DEFAULT=0
ANSWER=""

# Where the project comes from: none | existing | clone | admin (a new admin repo).
PROJECT_SOURCE="none"
CLONE_URL=""
GIT_NAME=""
GIT_EMAIL=""

# --------------------------------------------------------------------------------------------------
# Prompts. The answer is returned in ANSWER (not on stdout), so that giving up can end the script.
# --------------------------------------------------------------------------------------------------

section() {
  log ""
  log "$1"
  shift
  (($# == 0)) || printf '  %s\n' "$@"
}

read_answer() {
  printf '%s' "$1"
  ANSWER=""
  if ! IFS= read -r ANSWER && [[ -z "$ANSWER" ]]; then
    printf '\n'
    [[ "$EOF_IS_DEFAULT" -eq 1 ]] || die "aborted; $ABORT_NOTE"
  fi
  ANSWER="${ANSWER#"${ANSWER%%[![:space:]]*}"}"
  ANSWER="${ANSWER%"${ANSWER##*[![:space:]]}"}"
}

#   ask_value <label> <default> <validator> <what a valid value looks like> [optional]
# With "optional" an empty answer is allowed, and "none" clears the default.
ask_value() {
  local label="$1" default="$2" validator="$3" hint="$4" optional="${5:-}" suffix=""
  if [[ -n "$default" ]]; then
    suffix=" [$default]"
    [[ -z "$optional" ]] || suffix=" [$default; 'none' to clear]"
  elif [[ -n "$optional" ]]; then
    suffix=" [none]"
  fi
  while :; do
    read_answer "  $label$suffix: "
    ANSWER="${ANSWER:-$default}"
    if [[ -n "$optional" && ( -z "$ANSWER" || "$ANSWER" == none ) ]]; then
      ANSWER=""
      return 0
    fi
    if "$validator" "$ANSWER"; then return 0; fi
    log "  Not valid: '$ANSWER'. Expected: $hint."
  done
}

#   ask_yes_no <question> <default: 1 yes, 0 no>   -> status 0 for yes, 1 for no
ask_yes_no() {
  local choices="y/N"
  [[ "$2" -eq 0 ]] || choices="Y/n"
  while :; do
    read_answer "  $1 [$choices] "
    case "$ANSWER" in
      [Yy] | [Yy][Ee][Ss]) return 0 ;;
      [Nn] | [Nn][Oo]) return 1 ;;
      "") [[ "$2" -eq 1 ]]; return ;;
      *) log "  Please answer y or n." ;;
    esac
  done
}

#   ask_choice <default number> <option>...   -> ANSWER is the chosen number
ask_choice() {
  local default="$1" option n=0
  shift
  for option in "$@"; do
    n=$((n + 1))
    log "    $n) $option"
  done
  while :; do
    read_answer "  Choice [$default]: "
    ANSWER="${ANSWER:-$default}"
    if [[ "$ANSWER" =~ ^[1-9]$ ]] && ((ANSWER <= n)); then return 0; fi
    log "  Please enter a number from 1 to $n."
  done
}

# --------------------------------------------------------------------------------------------------
# Execution steps: one table for the summary and for the headers while running
# --------------------------------------------------------------------------------------------------

readonly STEP_ORDER=(
  pause backup move dependencies orchestrator program project deploy runner claude docker exchange sudo
  permissions save files validate
)
declare -Ar STEP_TITLE=(
  [pause]="Pause the pipeline"
  [backup]="Back up"
  [move]="Move the workspaces"
  [dependencies]="Prerequisites"
  [orchestrator]="Orchestrator user"
  [program]="agent-kit program"
  [project]="Project"
  [deploy]="Deploy user"
  [runner]="Runner user"
  [claude]="Claude Code"
  [docker]="Rootless Docker"
  [exchange]="Exchange and configuration"
  [sudo]="Sudo rules"
  [permissions]="Project permissions"
  [save]="Save the options"
  [files]="Project files"
  [validate]="Validate"
)
declare -Ar STEP_TEXT=(
  [pause]="Stops new runs and waits for a running one, so nothing changes under a working agent."
  [backup]="Copies the pipeline database and the kit's project files, so the update can be rolled back."
  [move]="Moves the runner's home, workspaces and caches to the new directory. Its Docker stops meanwhile."
  [dependencies]="Installs only the tools that are missing, from your distribution or as pinned versions."
  [orchestrator]="The user that runs cron and holds the Git token. Its home is closed to other users."
  [program]="Installs the tool as a root-owned copy, so that agents cannot change it."
  [project]="Gets the repository and adds the agents, skills and templates. Your own files are kept."
  [deploy]="The only user with access to your servers. The agents never see its keys."
  [runner]="Runs all agents and all repository code, without your Git token or deploy keys."
  [claude]="Installs Claude Code for the runner user, because the agents run as that user."
  [docker]="Gives the runner its own Docker daemon without root, for tests that start containers."
  [exchange]="Sets up how the orchestrator and the runner hand work to each other."
  [sudo]="Allows only the user switches agent-kit needs. Checked with visudo before it is installed."
  [permissions]="Keeps the runner out of the project; with deploy on, the deploy user may read it."
  [save]="Remembers your choices, so that an upgrade can reuse them."
  [files]="Replaces the kit's agents, skills and templates in the project. Your own files are kept."
  [validate]="Checks that the project's profile works with the new version."
)
ACTIVE_STEPS=()
CURRENT_STEP=""

step_applies() {
  case "$1" in
    pause | backup | files | validate) [[ "$UPDATE" -eq 1 ]] ;;
    move) [[ "$UPDATE" -eq 1 ]] && runner_move_needed ;;
    project) [[ "$UPDATE" -eq 0 && "$PROJECT_SOURCE" != none ]] ;;
    deploy) deploy_needed ;;
    claude) [[ "$INSTALL_CLAUDE" -eq 1 ]] ;;
    docker) [[ "$RUNNER_DOCKER" -eq 1 ]] ;;
    permissions) [[ "$UPDATE" -eq 1 || -n "$PROJECT" ]] ;;
    *) return 0 ;;
  esac
}

plan_steps() {
  local key
  ACTIVE_STEPS=()
  for key in "${STEP_ORDER[@]}"; do
    if step_applies "$key"; then ACTIVE_STEPS+=("$key"); fi
  done
}

print_steps() {
  local key n=0
  for key in "${ACTIVE_STEPS[@]}"; do
    n=$((n + 1))
    printf '  %2d. %s: %s\n' "$n" "${STEP_TITLE[$key]}" "${STEP_TEXT[$key]}"
  done
}

# Header of an execution step. Silent for the flag-based commands.
step() {
  local n
  [[ "$INTERACTIVE" -eq 1 ]] || return 0
  for n in "${!ACTIVE_STEPS[@]}"; do
    if [[ "${ACTIVE_STEPS[$n]}" == "$1" ]]; then
      CURRENT_STEP="${STEP_TITLE[$1]}"
      section "[$((n + 1))/${#ACTIVE_STEPS[@]}] $CURRENT_STEP" "${STEP_TEXT[$1]}"
    fi
  done
  return 0
}

# --------------------------------------------------------------------------------------------------
# Validators and defaults for the questions
# --------------------------------------------------------------------------------------------------

# The URLs are saved in world-readable files, so a token in one would leak.
url_has_credentials() { [[ "$1" =~ ^[Hh][Tt][Tt][Pp][Ss]?://[^/]*@ ]]; }
valid_public_url() { valid_remote_url "$1" && ! url_has_credentials "$1"; }
readonly URL_HINT="a git URL or path without a user name, password or token in it (git@host:me/app.git, https://host/me/app.git)"

is_ssh_url() { [[ "$1" == ssh://* || ( "$1" != *://* && "$1" =~ ^[^/]+:. ) ]]; }

valid_orchestrator_choice() {
  valid_user_name "$1" && [[ "$1" != root && "$1" != "$RUNNER_USER" ]] || return 1
  id -u "$1" >/dev/null 2>&1 || return 0
  ! grep -qwE "$ADMIN_GROUPS_RE" <<<"$(id -nG "$1")"
}

valid_deploy_choice() {
  valid_user_name "$1" && [[ "$1" != root && "$1" != "$RUNNER_USER" && "$1" != "$ORCH_USER" ]]
}

valid_package_list() {
  local name
  local -a names
  read -r -a names <<<"$1"
  for name in "${names[@]}"; do valid_package_name "$name" || return 1; done
}

# The directory's name is the project's name on this install, so no other project may have it.
free_project_name() {
  local name
  name="$(basename "$1")"
  valid_project_name "$name" && [[ -z "${PROJECT_PATHS[$name]:-}" || "${PROJECT_PATHS[$name]}" == "$1" ]]
}
readonly PROJECT_NAME_HINT="its last part is the project's name: letters, digits, '.', '_', '-', not used by another project"

valid_existing_project() { valid_project_path "$1" && [[ -d "$1" ]] && free_project_name "$(cd "$1" && pwd -P)"; }

# A new directory, an empty one, or the git checkout an interrupted install left there.
valid_checkout_target() {
  valid_layout_path "$1" && free_project_name "$(strip_trailing_slashes "$1")" || return 1
  [[ ! -e "$1" || -e "$1/.git" ]] || { [[ -d "$1" && -z "$(ls -A "$1")" ]]; }
}

valid_text() { [[ -n "$1" ]]; }

orchestrator_home() {
  local home base
  home="$(user_home "$ORCH_USER" || true)"
  if [[ -z "$home" ]]; then
    base="$(useradd -D 2>/dev/null | sed -n 's/^HOME=//p' || true)"
    home="${base:-/home}/$ORCH_USER"
  fi
  printf '%s' "$home"
}

# git@host:me/app.git, https://host/me/app -> app
repo_name() {
  local name
  name="$(strip_trailing_slashes "$1")"
  name="${name##*[/:]}"
  name="${name%.git}"
  printf '%s' "${name:-project}"
}

project_origin() {
  git -c safe.directory='*' -C "$1" config --get remote.origin.url 2>/dev/null || true
}

# Why rootless Docker cannot be set up here; nothing when it can.
docker_problem() {
  if [[ ! -d /run/systemd/system ]]; then
    printf 'systemd is not running here'
    return 0
  fi
  (
    PKG_MANAGER="$(detect_package_manager)"
    plan_docker
    printf '%s' "$DEPS_DOCKER_BLOCKED"
  )
}

# --------------------------------------------------------------------------------------------------
# Start: interactive mode or not, install or upgrade
# --------------------------------------------------------------------------------------------------

on_terminal() { [[ -t 0 && -t 1 ]]; }

# Only for a call without options (--etc-dir, which says where an install is, is allowed).
wizard_requested() {
  (($# == 0)) || [[ $# -eq 2 && "$1" == --etc-dir ]] || return 1
  on_terminal
}

has_earlier_install() { [[ -f "$1/layout.yaml" || -f "$1/install.conf" || -f "$1/deploy.yaml" ]]; }

project_list() {
  local names
  names="$(project_names | tr '\n' ' ')"
  printf '%s' "${names:-none yet}"
}

run_wizard() {
  local etc default=1 pulled="${AGENTKIT_WIZARD_PULLED:-0}"
  unset AGENTKIT_WIZARD_PULLED
  [[ "$(id -u)" -eq 0 ]] \
    || die "the interactive install needs root: run sudo $KIT_DIR/install.sh (or --help for all commands)"
  cd /
  INTERACTIVE=1
  etc="$(etc_dir_from_args "$@")"
  valid_layout_path "$etc" || die "invalid --etc-dir: '$etc'"
  CONFIG_DIR="$etc"
  SAFE_PATH="$BIN_DIR:/usr/bin:/bin" # until finalize_layout knows the final locations
  if [[ "$pulled" == 1 ]]; then
    wizard_upgrade "$etc" "$pulled" "$@"
    return
  fi
  section "agent-kit" "Press Enter to accept the value in [brackets]; Ctrl-C stops."
  if ! has_earlier_install "$etc"; then
    wizard_install
    return
  fi
  load_saved_options "$etc"
  load_projects
  clear_project
  ((${#PROJECT_PATHS[@]} > 0)) || default=2
  section "agent-kit is already installed here (settings in $etc)." \
    "Projects: $(project_list)" \
    "Upgrade gets the new version, backs up and refreshes everything with your saved options." \
    "The install questions add a project, or finish or change a setup. Other projects keep their settings;" \
    "running pipelines are not paused."
  ask_choice "$default" "Upgrade" "Run the install questions (also to add a project)" "Quit"
  case "$ANSWER" in
    1) wizard_upgrade "$etc" 0 "$@" ;;
    2) wizard_install ;;
    *) log "Nothing was changed."; exit 0 ;;
  esac
}

# --------------------------------------------------------------------------------------------------
# Install: questions
# --------------------------------------------------------------------------------------------------

wizard_install() {
  local first=1
  ! has_earlier_install "$CONFIG_DIR" || first=0
  SYSTEM=1
  [[ "$first" -eq 0 ]] || INSTALL_CLAUDE=1

  section "1/8 Orchestrator user" \
    "Runs the pipeline from cron and holds the Git token. It must not be an admin (sudo, wheel, docker)." \
    "It is created if it does not exist."
  ask_value "User" "$ORCH_USER" valid_orchestrator_choice "a lower-case name of a user who is not an admin"
  ORCH_USER="$ANSWER"

  ask_project
  ask_deploy
  ask_docker

  section "6/8 Claude Code" \
    "The agents run as the user $RUNNER_USER, which needs its own Claude Code and its own login." \
    "This runs the official installer as that user. You log in once, after the install."
  if ask_yes_no "Install Claude Code for $RUNNER_USER?" "$INSTALL_CLAUDE"; then INSTALL_CLAUDE=1; else INSTALL_CLAUDE=0; fi

  section "7/8 Extra packages" \
    "Your project's toolchain, as packages of this distribution, e.g. openjdk-21-jdk maven." \
    "The test gate runs your project's build and test commands on this server."
  ask_value "Packages, separated by spaces" "${EXTRA_PACKAGES[*]}" valid_package_list "package names" optional
  read -r -a EXTRA_PACKAGES <<<"$ANSWER"
  add_ssh_client

  ask_layout
}

ask_project() {
  local default=1 url dir path=""
  section "2/8 Project" \
    "The Git repository the agents work on. A clone goes into the orchestrator user's home." \
    "'Later' installs only the system part; run this again to add the project."
  if ((${#PROJECT_PATHS[@]} > 0)); then
    log "  Already set up: $(project_list)"
    log "  To change one of them, choose its checkout; anything else adds a project."
    default=2
  fi
  if ((${#PROJECT_PATHS[@]} == 1)); then path="${PROJECT_PATHS[*]}"; fi
  clear_project
  ask_choice "$default" "Clone it from a Git URL" "Use a checkout that is already on this server" "Later"
  case "$ANSWER" in
    3) PROJECT_SOURCE=none; return 0 ;;
    2) ask_existing_project "$path"; return 0 ;;
  esac
  ask_value "Git URL" "" valid_public_url "$URL_HINT"
  url="$ANSWER"
  CLONE_URL="$url"
  dir="$(orchestrator_home)/projects/$(repo_name "$url")"

  section "3/8 Where agent-kit keeps its files" \
    "The backlog, specs, agents and settings can live in the project's repository, or in a separate" \
    "admin repository, so that the project's own history holds only code."
  ask_choice 1 "In the project's repository" "In a separate admin repository"
  if [[ "$ANSWER" == 1 ]]; then
    PROJECT_SOURCE=clone
  else
    PROJECT_SOURCE=admin
    CODE_URL="$url"
    dir+="-admin"
    section "Admin repository" \
      "Without a URL it is created on this server only, and you back it up yourself."
    ask_value "URL of an existing (or empty) admin repository" "" valid_public_url "$URL_HINT" optional
    ADMIN_URL="$ANSWER"
    ask_git_identity
  fi
  ask_value "Directory" "$dir" valid_checkout_target \
    "an absolute path that is new, empty or a git checkout; $PROJECT_NAME_HINT"
  PROJECT="$(strip_trailing_slashes "$ANSWER")"
}

#   ask_existing_project <default path>
ask_existing_project() {
  local name
  PROJECT_SOURCE=existing
  ask_value "Path" "$1" valid_existing_project \
    "the absolute path of an existing directory; $PROJECT_NAME_HINT"
  PROJECT="$(cd "$ANSWER" && pwd -P)"
  name="$(current_project_name)"
  if [[ -n "${PROJECT_PATHS[$name]:-}" ]]; then select_project "$name"; fi # its saved options
  section "3/8 Where agent-kit keeps its files"
  if project_in_admin_mode; then
    log "  $PROJECT is an admin repository already; that stays as it is."
  else
    log "  In $PROJECT. (For a separate admin repository, start again and choose to clone the project.)"
  fi
}

# The first commit of a new admin repository needs an author.
ask_git_identity() {
  if id -u "$ORCH_USER" >/dev/null 2>&1 && has_git_identity; then return 0; fi
  section "Git identity" "The name and e-mail for the first commit in the admin repository. Use your own."
  ask_value "Name" "" valid_text "a name"
  GIT_NAME="$ANSWER"
  ask_value "E-mail" "" valid_text "an e-mail address"
  GIT_EMAIL="$ANSWER"
}

# Another project deploys: the deploy user is shared, so its name is settled.
other_project_deploys() {
  local name own=""
  [[ -z "$PROJECT" ]] || own="$(current_project_name)"
  for name in $(project_names); do
    [[ "$name" == "$own" || "${PROJECT_DEPLOYS[$name]}" -ne 1 ]] || return 0
  done
  return 1
}

ask_deploy() {
  local url="$CLONE_URL" admin=""
  section "4/8 Deploy" \
    "agent-kit can deploy releases with Ansible, as a separate user, so the agents never hold server keys." \
    "Without deploy, a task ends when its merge request is merged. You can turn it on later."
  if [[ "$PROJECT_SOURCE" == none && ${#PROJECT_PATHS[@]} -gt 0 ]]; then
    log "  This is set for each project; yours stay as they are."
    return 0
  fi
  if ! ask_yes_no "Set up deploy?" "$DEPLOY"; then
    DEPLOY=0
    return 0
  fi
  DEPLOY=1
  if other_project_deploys; then
    log "  Deploy user: $DEPLOY_USER, shared by all projects of this install: the playbooks of each can read the"
    log "  deploy keys of all. docs/security.md says when a project should have its own VM."
  else
    ask_value "Deploy user (created if missing)" "$DEPLOY_USER" valid_deploy_choice \
      "a lower-case user name other than root, $RUNNER_USER and $ORCH_USER"
    DEPLOY_USER="$ANSWER"
  fi
  [[ "$PROJECT_SOURCE" != none ]] || return 0
  if [[ "$PROJECT_SOURCE" == existing ]]; then
    url="$REMOTE_URL"
    if project_in_admin_mode; then
      admin="${ADMIN_REMOTE_URL:-$(project_origin "$PROJECT")}"
      [[ -n "$url" ]] || url="$(sed -n 's/^  code_remote_url: //p' "$PROJECT/.agents/profile.yaml" | head -n 1)"
    fi
    [[ -n "$url" ]] || url="$(project_origin "$PROJECT")"
  elif [[ "$PROJECT_SOURCE" == admin ]]; then
    admin="${ADMIN_URL:-$PROJECT.git}"
  fi
  log "  The deploy user reads the code from its own copy of the repository (read access is enough)."
  ask_value "Git URL for the deploy user" "$url" valid_public_url "$URL_HINT"
  REMOTE_URL="$ANSWER"
  ADMIN_REMOTE_URL=""
  [[ -n "$admin" ]] || return 0
  log "  It also reads the profile and your production approvals from the admin repository."
  ask_value "Admin repository URL for the deploy user" "$admin" valid_public_url "$URL_HINT"
  ADMIN_REMOTE_URL="$ANSWER"
}

ask_docker() {
  local problem default="$RUNNER_DOCKER"
  section "5/8 Rootless Docker" \
    "Lets the project's tests start containers. The runner gets its own Docker daemon without root rights."
  problem="$(docker_problem)"
  if [[ -n "$problem" ]]; then
    log "  It cannot be set up right now: $problem."
    default=0
  fi
  if ! ask_yes_no "Set up rootless Docker?" "$default"; then
    RUNNER_DOCKER=0
    return 0
  fi
  RUNNER_DOCKER=1
  log "  Images and volumes can grow large; name a directory on a bigger disk if you have one."
  ask_value "Docker data directory (none: in the runner's home)" "$DOCKER_DATA_DIR" valid_layout_path \
    "an absolute path without spaces" optional
  DOCKER_DATA_DIR="$ANSWER"
  log "  The memory limit covers everything the runner starts, containers included."
  ask_value "Memory limit" "$RUNNER_MEMORY" valid_memory_limit "a size like 8G, a share like 75%, or infinity"
  RUNNER_MEMORY="$ANSWER"
}

# git over SSH needs an ssh client, which minimal servers lack and git does not always bring along.
add_ssh_client() {
  local package="openssh-clients"
  is_ssh_url "$CLONE_URL" || is_ssh_url "$REMOTE_URL" || return 0
  ! command -v ssh >/dev/null 2>&1 || return 0
  case "$(detect_package_manager)" in
    apt) package="openssh-client" ;;
    pacman) package="openssh" ;;
  esac
  EXTRA_PACKAGES+=("$package")
  log "  Added $package: the Git URL uses SSH, and this server has no ssh client."
}

ask_layout() {
  section "8/8 Install locations" \
    "The program goes to $VENV_DIR, settings to $CONFIG_DIR, data to $STATE_ROOT and" \
    "$RUNNER_ROOT. These suit most servers. The last one grows most: workspaces, caches and temp" \
    "files of the agents. A changed location does not move an older install."
  ask_yes_no "Change them?" 0 || return 0
  ask_value "Program" "$VENV_DIR" valid_layout_path "an absolute path without spaces"
  VENV_DIR="$ANSWER"
  ask_value "Commands" "$BIN_DIR" valid_layout_path "an absolute path without spaces"
  BIN_DIR="$ANSWER"
  ask_value "Settings" "$CONFIG_DIR" valid_layout_path "an absolute path without spaces"
  CONFIG_DIR="$ANSWER"
  ask_value "Deploy state and exchange" "$STATE_ROOT" valid_layout_path "an absolute path without spaces"
  STATE_ROOT="$ANSWER"
  if [[ -f "$CONFIG_DIR/install.conf" ]]; then
    log "  The runner's home and workspaces stay in $RUNNER_ROOT; to move them, choose Upgrade and change runner_root."
    return 0
  fi
  ask_value "Runner's home and work" "$RUNNER_ROOT" valid_layout_path "an absolute path without spaces"
  RUNNER_ROOT="$ANSWER"
}

# --------------------------------------------------------------------------------------------------
# Install: summary, confirmation, project, checklist
# --------------------------------------------------------------------------------------------------

quoted_command() {
  local out
  printf -v out '%q ' "$@"
  printf '%s' "${out% }"
}

# The --system command with the same options, one line, safe to paste.
equivalent_command() {
  local -a args=("$KIT_DIR/install.sh" --system --yes --orchestrator-user "$ORCH_USER")
  if deploy_needed; then
    args+=(--deploy-user "$DEPLOY_USER")
    [[ -z "$DEPLOY_HOME" ]] || args+=(--deploy-home "$DEPLOY_HOME")
  fi
  [[ "$DEPLOY" -eq 1 ]] || args+=(--no-deploy)
  [[ -z "$PROJECT" ]] || args+=(--project "$PROJECT")
  [[ -z "$REMOTE_URL" ]] || args+=(--remote-url "$REMOTE_URL")
  [[ -z "$ADMIN_REMOTE_URL" ]] || args+=(--admin-remote-url "$ADMIN_REMOTE_URL")
  if [[ "$RUNNER_DOCKER" -eq 1 ]]; then
    [[ -z "$DOCKER_DATA_DIR" ]] || args+=(--docker-data-dir "$DOCKER_DATA_DIR")
  else
    args+=(--no-docker)
  fi
  [[ "$RUNNER_MEMORY" == "75%" ]] || args+=(--runner-memory "$RUNNER_MEMORY")
  [[ "$INSTALL_CLAUDE" -eq 0 ]] || args+=(--install-claude)
  [[ ${#EXTRA_PACKAGES[@]} -eq 0 ]] || args+=(--extra-packages "${EXTRA_PACKAGES[*]}")
  [[ "$VENV_DIR" == "$DEFAULT_PREFIX" ]] || args+=(--prefix "$VENV_DIR")
  [[ "$BIN_DIR" == "$DEFAULT_BIN_DIR" ]] || args+=(--bin-dir "$BIN_DIR")
  [[ "$CONFIG_DIR" == "$DEFAULT_ETC_DIR" ]] || args+=(--etc-dir "$CONFIG_DIR")
  [[ "$STATE_ROOT" == "$DEFAULT_STATE_DIR" ]] || args+=(--state-dir "$STATE_ROOT")
  [[ "$RUNNER_ROOT" == "$DEFAULT_RUNNER_ROOT" ]] || args+=(--runner-root "$RUNNER_ROOT")
  quoted_command "${args[@]}"
}

# Arguments of the project part (run as the orchestrator user).
project_part_args() {
  PROJECT_ARGS=("$PROJECT")
  if [[ "$PROJECT_SOURCE" == admin ]]; then
    PROJECT_ARGS=(--admin-repo --code-url "$CODE_URL")
    [[ -z "$ADMIN_URL" ]] || PROJECT_ARGS+=(--admin-url "$ADMIN_URL")
    PROJECT_ARGS+=("$PROJECT")
  fi
}

print_choices() {
  local key value
  local -a keys=("${SHOWN_OPTIONS[@]}")
  if [[ -n "$PROJECT" || ${#PROJECT_PATHS[@]} -eq 0 ]]; then keys+=("${PROJECT_CONF_KEYS[@]}"); fi
  for key in "${keys[@]}"; do
    case "$key" in
      deploy_user | deploy_home) deploy_needed || continue ;;
      docker_data_dir | runner_memory) [[ "$RUNNER_DOCKER" -eq 1 ]] || continue ;;
    esac
    value="$(option_value "$key")"
    [[ -n "$value" ]] || continue
    case "$key:$value" in
      deploy:0 | docker:0 | install_claude:0) value=no ;;
      deploy:1 | docker:1 | install_claude:1) value=yes ;;
    esac
    printf '  %-18s %s\n' "$key" "$value"
  done
}

confirm_install() {
  [[ -z "$PROJECT" ]] || register_project
  plan_steps
  section "Summary"
  print_choices
  log ""
  (print_dependency_plan) # a subshell: the plan is computed again when it is carried out
  section "Steps"
  print_steps
  if [[ "$PROJECT_SOURCE" == clone || "$PROJECT_SOURCE" == admin ]]; then
    section "It runs without further questions, except when the project cannot be read: the orchestrator user" \
      "may need an SSH key or a password for it. You can also skip the project then."
  fi
  section "To do the same without questions, once the project is on the server:"
  log "  sudo $(equivalent_command)"
  if [[ -n "$PROJECT" ]]; then
    project_part_args
    log "  sudo -u $ORCH_USER $(quoted_command "$KIT_DIR/install.sh" "${PROJECT_ARGS[@]}")"
  fi
  log ""
  ask_yes_no "Start?" 0 || die "aborted; $ABORT_NOTE"
  ASSUME_YES=1
  ABORT_NOTE="the install is not finished: run it again to continue"
  trap wizard_exit EXIT
}

wizard_exit() {
  local status=$?
  [[ "$status" -ne 0 ]] || return 0
  warn "the install stopped at: ${CURRENT_STEP:-the start}. Fix the problem and run sudo $KIT_DIR/install.sh again:"
  warn "  finished steps are recognised, but the questions are asked again."
}

# In system_install, once the orchestrator user and the tools exist.
fetch_project() {
  local name
  [[ "$INTERACTIVE" -eq 1 && "$UPDATE" -eq 0 && "$PROJECT_SOURCE" != none ]] || return 0
  name="$(current_project_name)"
  step project
  while ! get_project; do
    section "The project is not ready." \
      "A new user has no access to private repositories yet. An SSH key works for git@ and ssh:// URLs."
    ask_choice 1 "Try again" "Show the orchestrator user's SSH key (created if missing), then try again" \
      "Use another Git URL" "Skip the project and finish the system part"
    case "$ANSWER" in
      2) show_orchestrator_key ;;
      3) change_project_url ;;
      4)
        warn "the project was skipped: run sudo $KIT_DIR/install.sh again to add it"
        PROJECT="" PROJECT_SOURCE=none REMOTE_URL="" ADMIN_REMOTE_URL=""
        forget_project "$name"
        load_projects # a project that was registered before keeps its saved options
        return 0 ;;
    esac
  done
  # Registered before the clone; its URL may have changed since.
  forget_project "$name"
  resolve_project
  register_project
}

# Runs as a condition, where `set -e` is off: every failure returns explicitly.
get_project() {
  local parent
  parent="$(dirname "$PROJECT")"
  if [[ "$PROJECT_SOURCE" != existing ]]; then
    as_orchestrator mkdir -p "$parent" || { warn "$ORCH_USER cannot create $parent"; return 1; }
  fi
  if [[ "$PROJECT_SOURCE" == clone ]] && ! as_orchestrator test -e "$PROJECT/.git"; then
    log "cloning $CLONE_URL into $PROJECT"
    as_orchestrator git clone -- "$CLONE_URL" "$PROJECT" || return 1
  fi
  if [[ "$PROJECT_SOURCE" == admin ]]; then
    log "checking access to $CODE_URL"
    as_orchestrator git ls-remote -q -- "$CODE_URL" >/dev/null || return 1
    if [[ -n "$GIT_NAME" ]]; then
      as_orchestrator git config --global user.name "$GIT_NAME" || return 1
      as_orchestrator git config --global user.email "$GIT_EMAIL" || return 1
    fi
  elif ! as_orchestrator test -w "$PROJECT"; then
    warn "$ORCH_USER cannot write to $PROJECT; it must own the checkout (chown -R $ORCH_USER: $PROJECT)"
    return 1
  fi
  project_part_args
  run_project_part --no-next-steps "${PROJECT_ARGS[@]}"
}

change_project_url() {
  local old="$CLONE_URL"
  if [[ "$PROJECT_SOURCE" == existing ]]; then
    log "  The project is a checkout on this server; there is no URL to change."
    return 0
  fi
  ask_value "Git URL" "$old" valid_public_url "$URL_HINT"
  CLONE_URL="$ANSWER"
  [[ "$PROJECT_SOURCE" != admin ]] || CODE_URL="$ANSWER"
  # The deploy user read the same URL: keep them the same.
  if [[ "$REMOTE_URL" == "$old" ]]; then REMOTE_URL="$ANSWER"; fi
}

show_orchestrator_key() {
  local home key
  home="$(user_home "$ORCH_USER")"
  key="$home/.ssh/id_ed25519"
  if ! command -v ssh-keygen >/dev/null 2>&1; then
    warn "ssh-keygen is not installed (install the OpenSSH client), or use an https:// URL"
    return 0
  fi
  if ! as_orchestrator test -f "$key"; then
    as_orchestrator mkdir -p -m 0700 "$home/.ssh"
    as_orchestrator ssh-keygen -q -t ed25519 -N '' -C "agent-kit $ORCH_USER" -f "$key"
  fi
  section "Add this public key to the Git account the pipeline uses, or to the project as a deploy key" \
    "with write access (the orchestrator pushes the agents' branches):"
  log ""
  as_orchestrator ssh-keygen -y -f "$key"
  log ""
  read_answer "  Press Enter when the key is added. "
}

print_checklist() {
  local n=0 project="${PROJECT:-<project>}" home
  if [[ -z "$PROJECT" && ${#PROJECT_PATHS[@]} -gt 0 ]]; then
    section "The install is done. Your projects keep their settings: $(project_list)"
    return 0
  fi
  section "The install is done. What is left needs you:"
  if [[ -z "$PROJECT" ]]; then
    checklist_item "Add the project" "Only the system part is installed so far." "sudo $KIT_DIR/install.sh"
  fi
  if [[ "$INSTALL_CLAUDE" -eq 0 ]]; then
    checklist_item "Install Claude Code for $RUNNER_USER" "Skip this if it is installed for all users." \
      "sudo -u $RUNNER_USER -i bash -c 'curl -fsSL $CLAUDE_INSTALLER_URL | bash'"
  fi
  checklist_item "Log the runner in to Claude" "The agents use this login. Leave with /exit when it is done." \
    "sudo -u $RUNNER_USER -i claude"
  if [[ "$DEPLOY" -eq 1 ]]; then
    home="$(user_home "$DEPLOY_USER")"
    checklist_item "Give the deploy user its credentials" \
      "An SSH key for your servers in $home/.ssh, a vault password file, and read access to the repository." \
      "see docs/install.md, Credentials"
  fi
  checklist_item "Configure the project" "Claude asks about your stack, tests and Git host, and writes the profile." \
    "sudo -iu $ORCH_USER" "cd $(quoted_command "$project") && claude      # then: /configure-project"
  checklist_item "Commit and push the new files" "The agents only see what is on the default branch." \
    "git add .claude .agents .gitignore backlog design specs && git commit -m 'Add agent-kit' && git push"
  checklist_item "Plan the work" "Describe the product in .agents/product.md; Claude turns it into tasks." \
    "/plan-backlog, then: agentctl promote 0.1.0"
  checklist_item "Add the Git token and the cron jobs" "This starts the pipeline, so do it last." \
    "see docs/operations.md, Secrets for cron and Crontab"
}

# Uses n of print_checklist.
checklist_item() {
  local title="$1" text="$2"
  shift 2
  n=$((n + 1))
  section "  $n. $title" "   $text"
  printf '       %s\n' "$@"
}

# --------------------------------------------------------------------------------------------------
# Upgrade
# --------------------------------------------------------------------------------------------------

wizard_upgrade() {
  local etc="$1" pulled="$2"
  shift 2
  if [[ "$pulled" == 1 ]]; then
    has_earlier_install "$etc" || die "no earlier install found in $etc"
    load_saved_options "$etc"
    load_projects
  fi
  ((${#PROJECT_PATHS[@]} > 0)) \
    || die "there is no project to upgrade yet: run sudo $KIT_DIR/install.sh again and choose the install questions"
  if [[ "$pulled" != 1 ]]; then
    KIT_PULLED=0
    pull_kit
    if [[ "$KIT_PULLED" -eq 1 ]]; then
      log "  Starting the new version of the installer."
      exec env AGENTKIT_WIZARD_PULLED=1 bash "$KIT_DIR/install.sh" "$@"
    fi
  fi
  UPDATE=1
  snapshot_options
  review_options
  # The current project's options now mean "given on the command line": nothing is (see main).
  clear_project
  DEPLOY=""
}

# git in the kit checkout as its owner, so that no root-owned files appear in it.
kit_owner_git() {
  local owner home
  owner="$(stat -c '%U' "$KIT_DIR")"
  if [[ "$owner" == "$(id -un)" ]]; then
    kit_git "$@"
    return
  fi
  home="$(user_home "$owner")"
  runuser -u "$owner" -- env -i HOME="$home" USER="$owner" LOGNAME="$owner" PATH="$PATH" LANG=C.UTF-8 \
    git -C "$KIT_DIR" "$@"
}

continue_without_pull() {
  log "  $1"
  ask_yes_no "Go on with the version that is in $KIT_DIR now?" 1 || die "aborted; $ABORT_NOTE"
}

# Offers a fast-forward pull of the kit checkout. Sets KIT_PULLED=1 when the checkout changed.
pull_kit() {
  local branch upstream ahead behind counts
  section "New version" "Looks for new commits of agent-kit for $KIT_DIR."
  NEW_KIT_COMMIT="$(current_kit_commit)"
  check_kit_checkout # stops on uncommitted changes
  [[ "$NEW_KIT_COMMIT" != unknown ]] || { continue_without_pull "There is no Git history to update from."; return 0; }
  if [[ "$(stat -c '%U' "$KIT_DIR")" == UNKNOWN ]]; then
    continue_without_pull "The checkout belongs to a user that does not exist here, so it cannot be pulled safely."
    return 0
  fi
  if ! branch="$(kit_owner_git symbolic-ref --short -q HEAD)"; then
    continue_without_pull "A fixed commit is checked out, not a branch (as after a rollback)."
    return 0
  fi
  if ! upstream="$(kit_owner_git rev-parse --abbrev-ref '@{upstream}' 2>/dev/null)"; then
    continue_without_pull "The branch $branch follows no remote branch."
    return 0
  fi
  if ! kit_owner_git fetch -q; then
    continue_without_pull "Fetching failed (see above)."
    return 0
  fi
  counts="$(kit_owner_git rev-list --left-right --count "HEAD...$upstream")"
  read -r ahead behind <<<"$counts"
  if [[ "$behind" -eq 0 ]]; then
    log "  $branch has everything from $upstream."
    return 0
  fi
  if [[ "$ahead" -gt 0 ]]; then
    continue_without_pull "$branch and $upstream have both changed; merge them yourself to get the $behind new commits."
    return 0
  fi
  log "  $behind new commits in $upstream:"
  kit_owner_git --no-pager log --oneline --no-decorate -n 30 "HEAD..$upstream" | sed 's/^/    /'
  if ! ask_yes_no "Get them?" 1; then
    log "  Going on with the current version."
    return 0
  fi
  if ! kit_owner_git merge -q --ff-only "$upstream"; then
    continue_without_pull "Pulling failed (see above)."
    return 0
  fi
  KIT_PULLED=1
}

readonly REVIEW_OPTIONS=(
  orchestrator_user deploy_user deploy_home docker docker_data_dir runner_memory install_claude extra_packages
  runner_root
)
readonly REVIEW_PROJECT_OPTIONS=(remote_url admin_remote_url deploy)
declare -Ar OPTION_TEXT=(
  [orchestrator_user]="Runs cron and holds the Git token. Must not be an admin."
  [deploy_user]="Runs Ansible and holds the keys to your servers."
  [deploy_home]="Home directory, used only when the deploy user is created."
  [remote_url]="Where the deploy user reads the code from."
  [admin_remote_url]="Where the deploy user reads the admin repository from (admin repo mode only)."
  [deploy]="Deploy releases with Ansible (yes or no; shown as 1 or 0)."
  [docker]="Rootless Docker for the runner's tests (yes or no; shown as 1 or 0)."
  [docker_data_dir]="Where the runner's Docker keeps images and volumes."
  [runner_memory]="Memory limit for everything the runner starts, e.g. 8G or 75%."
  [install_claude]="Install Claude Code for the runner if it is missing (yes or no; shown as 1 or 0)."
  [extra_packages]="Distribution packages for your project's toolchain."
  [runner_root]="The runner's home, workspaces, caches and temp files. A new directory, e.g. on a larger disk: they move there."
)

# One numbered list: the options of the install, then those of each project (as <name>/<key>).
review_options() {
  local row key n name source value
  local -a rows=("${REVIEW_OPTIONS[@]}")
  for name in $(project_names); do
    for key in "${REVIEW_PROJECT_OPTIONS[@]}"; do rows+=("$name/$key"); done
  done
  while :; do
    section "Options" "Saved by the last install. Enter a number to change one, or press Enter to go on."
    n=0
    for row in "${rows[@]}"; do
      n=$((n + 1))
      key="${row##*/}"
      if [[ "$row" == */* ]]; then
        name="${row%/*}"
        select_project "$name"
        [[ "$key" != "${REVIEW_PROJECT_OPTIONS[0]}" ]] || log "  Project $name ($PROJECT)"
        source="${OPTION_SOURCE[$row]:-saved}"
        [[ "$source" != override ]] || source="changed"
      else
        source="${OPTION_SOURCE[$key]:-default}"
        [[ "$(option_value "$key")" == "${OPTION_SNAPSHOT[$key]}" ]] || source="changed"
      fi
      value="$(option_value "$key")"
      printf '  %2d) %-18s %s (%s)\n' "$n" "$key" "${value:-<none>}" "$source"
    done
    log "  Locations stay as they are: $VENV_DIR, $BIN_DIR, $CONFIG_DIR, $STATE_ROOT"
    read_answer "  Change number [go on]: "
    [[ -n "$ANSWER" ]] || return 0
    if [[ "$ANSWER" =~ ^[0-9]{1,4}$ ]] && ((10#$ANSWER >= 1 && 10#$ANSWER <= n)); then
      row="${rows[$((10#$ANSWER - 1))]}"
      if [[ "$row" == */* ]]; then change_project_option "$row"; else change_option "$row"; fi
    else
      log "  Please enter a number from 1 to $n."
    fi
  done
}

#   change_project_option <name>/<key>
change_project_option() {
  local key="${1##*/}" before
  select_project "${1%/*}"
  before="$(option_value "$key")"
  change_option "$key"
  [[ "$(option_value "$key")" != "$before" ]] || return 0
  OPTION_SOURCE[$1]=override
  register_project
}

change_option() {
  local key="$1"
  log "  $key: ${OPTION_TEXT[$key]}"
  while :; do
    read_answer "  New value [keep; 'none' to clear]: "
    [[ -n "$ANSWER" ]] || return 0
    [[ "$ANSWER" != none ]] || ANSWER=""
    case "$key:$ANSWER" in
      deploy:[Yy]* | docker:[Yy]* | install_claude:[Yy]*) ANSWER=1 ;;
      deploy:[Nn]* | docker:[Nn]* | install_claude:[Nn]*) ANSWER=0 ;;
    esac
    if [[ "$key" == *remote_url ]] && url_has_credentials "$ANSWER"; then
      log "  Not saved: the URL holds a user name or token, and these settings are readable by every user."
    elif set_option "$key" "$ANSWER"; then
      return 0
    else
      log "  Not valid for $key: '$ANSWER'."
    fi
  done
}

# --------------------------------------------------------------------------------------------------
# After an upgrade: commit and push the project files the update changed
# --------------------------------------------------------------------------------------------------

# Where the kit writes in a project; nothing else is ever committed.
readonly PUBLISH_PATHS=(.claude .agents .gitignore backlog design specs)
PUBLISH_BLOCKED=""
PUBLISH_BRANCH=""
PUBLISH_REMOTE=""
# 1 when the commit was made but could not be pushed.
COMMITTED_NOT_PUSHED=0

project_git() { as_orchestrator env GIT_TERMINAL_PROMPT=0 git -C "$PROJECT" "$@"; }

has_git_identity() {
  [[ -n "$(as_orchestrator git config --get user.name 2>/dev/null)" \
    && -n "$(as_orchestrator git config --get user.email 2>/dev/null)" ]]
}

# Before the update: may its changes be committed on their own afterwards? Sets PUBLISH_BLOCKED to the reason
# if not.
check_publishable() {
  local upstream default counts changes
  PUBLISH_BLOCKED="" PUBLISH_BRANCH="" PUBLISH_REMOTE=""
  if ! changes="$(project_git status --porcelain 2>/dev/null)"; then
    PUBLISH_BLOCKED="it is not a git repository"
  elif [[ -n "$changes" ]]; then
    PUBLISH_BLOCKED="it had uncommitted changes before the update"
  elif ! PUBLISH_BRANCH="$(project_git symbolic-ref --short -q HEAD)"; then
    PUBLISH_BLOCKED="no branch is checked out"
  elif ! upstream="$(project_git rev-parse --abbrev-ref '@{upstream}' 2>/dev/null)"; then
    PUBLISH_BLOCKED="the branch $PUBLISH_BRANCH follows no remote branch"
  elif [[ -z "$(project_git config user.name)" || -z "$(project_git config user.email)" ]]; then
    PUBLISH_BLOCKED="$ORCH_USER has no git identity (git config --global user.name and user.email)"
  fi
  [[ -z "$PUBLISH_BLOCKED" ]] || return 0
  PUBLISH_REMOTE="$(project_git config "branch.$PUBLISH_BRANCH.remote")"
  if ! project_git fetch -q "$PUBLISH_REMOTE" \
    || ! default="$(project_git ls-remote --symref "$PUBLISH_REMOTE" HEAD)"; then
    PUBLISH_BLOCKED="$ORCH_USER cannot reach the remote without a password"
    return 0
  fi
  default="$(sed -n 's|^ref: refs/heads/\([^[:space:]]*\).*|\1|p' <<<"$default" | head -n 1)"
  if [[ "$upstream" != "$PUBLISH_REMOTE/$default" ]]; then
    PUBLISH_BLOCKED="$PUBLISH_BRANCH is not the default branch (${default:-unknown})"
    return 0
  fi
  counts="$(project_git rev-list --left-right --count "HEAD...$upstream")"
  [[ "$counts" == "0"$'\t'"0" ]] || PUBLISH_BLOCKED="$PUBLISH_BRANCH and $upstream differ"
}

# The answers of check_publishable for each project: it runs before the update, publishing after it.
declare -A PUBLISH_NOTES=()

note_publishable() {
  check_publishable
  PUBLISH_NOTES[$(current_project_name)]="$PUBLISH_BRANCH"$'\t'"$PUBLISH_REMOTE"$'\t'"$PUBLISH_BLOCKED"
}

recall_publishable() {
  local note rest
  note="${PUBLISH_NOTES[$(current_project_name)]}"
  PUBLISH_BRANCH="${note%%$'\t'*}"
  rest="${note#*$'\t'}"
  PUBLISH_REMOTE="${rest%%$'\t'*}"
  PUBLISH_BLOCKED="${rest#*$'\t'}"
}

# Status 0 when the changes are on the remote's default branch.
publish_project_files() {
  local path
  local -a paths=() existing=()
  EOF_IS_DEFAULT=1
  section "Commit and push" \
    "The update changed files in $PROJECT. The agents only see them on the default branch."
  if [[ -n "$PUBLISH_BLOCKED" ]]; then
    log "  Please do this yourself: $PUBLISH_BLOCKED."
    return 1
  fi
  for path in "${PUBLISH_PATHS[@]}"; do
    if as_orchestrator test -e "$PROJECT/$path"; then existing+=("$path"); fi
  done
  while IFS= read -r -d '' path; do
    paths+=("${path:3}")
  done < <(project_git status --porcelain -z --no-renames --untracked-files=all -- "${existing[@]}")
  if [[ ${#paths[@]} -eq 0 ]]; then
    log "  Git sees no changes (the files are ignored)."
    return 1
  fi
  project_git add -- "${paths[@]}" || return 1
  project_git --no-pager diff --cached --stat -- "${paths[@]}"
  if ask_yes_no "Show the full diff?" 0; then project_git --no-pager diff --cached -- "${paths[@]}"; fi
  if ! ask_yes_no "Commit these files and push them to $PUBLISH_REMOTE/$PUBLISH_BRANCH?" 0; then
    project_git reset -q -- "${paths[@]}" || true
    return 1
  fi
  if ! project_git commit -q -m "Update agent-kit to $(short_commit "$NEW_KIT_COMMIT")" -- "${paths[@]}"; then
    warn "the commit failed; the files are staged in $PROJECT"
    return 1
  fi
  COMMITTED_NOT_PUSHED=1
  if ! project_git push -q "$PUBLISH_REMOTE" "HEAD:refs/heads/$PUBLISH_BRANCH"; then
    warn "the push was refused (a protected branch?). The commit is only in $PROJECT."
    return 1
  fi
  COMMITTED_NOT_PUSHED=0
  log "  Pushed to $PUBLISH_REMOTE/$PUBLISH_BRANCH."
}

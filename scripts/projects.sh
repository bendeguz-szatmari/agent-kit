# shellcheck shell=bash
# The projects of an install: one <etc-dir>/projects/<name>.conf each, plus <etc-dir>/deploy.d/<name>.yaml
# for a project with deploy. A project's name is its directory's name, as in the runner root, the exchange
# dir and the deploy state dir.
#
# Sourced by install.sh; uses its globals and helpers. PROJECT, REMOTE_URL, ADMIN_REMOTE_URL and DEPLOY are
# the options of the project being worked on; the PROJECT_* arrays hold every project, keyed by name.
# Defines functions and variables only.

readonly PROJECT_CONF_KEYS=(project remote_url admin_remote_url deploy)

declare -A PROJECT_PATHS=() PROJECT_REMOTES=() PROJECT_ADMIN_REMOTES=() PROJECT_DEPLOYS=()

# Same rule as agentkit.deploystate.PROJECT_NAME_RE; "exchange" is the exchange dir's name in the state dir.
valid_project_name() { [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$ && "$1" != "exchange" ]]; }

current_project_name() { basename "$PROJECT"; }

project_conf_file() { printf '%s/projects/%s.conf' "$CONFIG_DIR" "$1"; }
deploy_config_file() { printf '%s/deploy.d/%s.yaml' "$CONFIG_DIR" "$1"; }

project_names() {
  ((${#PROJECT_PATHS[@]} > 0)) || return 0
  printf '%s\n' "${!PROJECT_PATHS[@]}" | LC_ALL=C sort
}

# Make PROJECT absolute, without symlinks: its last part is the project's name everywhere.
resolve_project() {
  [[ -d "$PROJECT" ]] || die "project path does not exist: $PROJECT"
  PROJECT="$(cd "$PROJECT" && pwd -P)"
}

clear_project() {
  PROJECT=""
  REMOTE_URL=""
  ADMIN_REMOTE_URL=""
  DEPLOY=1
}

select_project() {
  PROJECT="${PROJECT_PATHS[$1]}"
  REMOTE_URL="${PROJECT_REMOTES[$1]}"
  ADMIN_REMOTE_URL="${PROJECT_ADMIN_REMOTES[$1]}"
  DEPLOY="${PROJECT_DEPLOYS[$1]}"
}

# Put the current project into the arrays (nothing is written yet).
register_project() {
  local name
  name="$(current_project_name)"
  valid_project_name "$name" \
    || die "invalid project name '$name' ($PROJECT): use a directory name of letters, digits, '.', '_' and '-'" \
      "that starts with a letter or digit and is not 'exchange'"
  [[ -z "${PROJECT_PATHS[$name]:-}" || "${PROJECT_PATHS[$name]}" == "$PROJECT" ]] \
    || die "a project named $name is already registered (${PROJECT_PATHS[$name]}): project directories need different names"
  PROJECT_PATHS[$name]="$PROJECT"
  PROJECT_REMOTES[$name]="$REMOTE_URL"
  PROJECT_ADMIN_REMOTES[$name]="$ADMIN_REMOTE_URL"
  PROJECT_DEPLOYS[$name]="$DEPLOY"
}

forget_project() {
  unset "PROJECT_PATHS[$1]" "PROJECT_REMOTES[$1]" "PROJECT_ADMIN_REMOTES[$1]" "PROJECT_DEPLOYS[$1]"
}

is_project_key() {
  local key
  for key in "${PROJECT_CONF_KEYS[@]}"; do [[ "$1" != "$key" ]] || return 0; done
  return 1
}

# The project keys of a key=value file. install.conf from before projects/ holds them among the machine's.
load_project_keys() {
  local file="$1" raw n=0
  while IFS= read -r raw || [[ -n "$raw" ]]; do
    n=$((n + 1))
    [[ "$raw" =~ ^([a-z_]+)=(.*)$ ]] || continue
    ! is_project_key "${BASH_REMATCH[1]}" \
      || apply_saved_option "$file" "$n" "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" saved
  done <"$file"
}

# Fill the arrays from projects/*.conf, else from the single project of an older install (install.conf, or
# deploy.yaml from before that). Leaves the current project's options as they were.
load_projects() {
  local file name found=0
  local -a current=("$PROJECT" "$REMOTE_URL" "$ADMIN_REMOTE_URL" "$DEPLOY")
  for file in "$CONFIG_DIR"/projects/*.conf; do
    [[ -f "$file" ]] || continue
    found=1
    clear_project
    load_project_keys "$file"
    name="$(basename "$file" .conf)"
    [[ -n "$PROJECT" && "$(current_project_name)" == "$name" ]] || die "$file: its project must be a path ending in /$name"
    register_project
  done
  if [[ "$found" -eq 0 ]]; then
    clear_project
    if [[ -f "$CONFIG_DIR/install.conf" ]]; then
      load_project_keys "$CONFIG_DIR/install.conf"
    elif [[ -f "$CONFIG_DIR/deploy.yaml" ]]; then
      derive_project_options "$CONFIG_DIR/deploy.yaml" "$SUDOERS_FILE"
    fi
    if [[ -n "$PROJECT" ]] && ! valid_project_name "$(current_project_name)"; then
      warn "the saved project $PROJECT is left out: its directory name cannot be a project name"
    elif [[ -n "$PROJECT" ]]; then
      register_project
    fi
  fi
  PROJECT="${current[0]}" REMOTE_URL="${current[1]}" ADMIN_REMOTE_URL="${current[2]}" DEPLOY="${current[3]}"
}

# The deploy user and its sudo rule are shared: needed while any project deploys. Before the first project
# is known, --no-deploy decides.
deploy_needed() {
  local name
  if ((${#PROJECT_PATHS[@]} == 0)); then
    [[ "$DEPLOY" -eq 1 ]]
    return
  fi
  for name in "${!PROJECT_DEPLOYS[@]}"; do
    [[ "${PROJECT_DEPLOYS[$name]}" -ne 1 ]] || return 0
  done
  return 1
}

# The rules for the current project's options, before anything is changed.
check_project_options() {
  [[ -z "$REMOTE_URL" ]] || valid_remote_url "$REMOTE_URL" || die "invalid --remote-url: $REMOTE_URL"
  [[ -z "$ADMIN_REMOTE_URL" ]] || valid_remote_url "$ADMIN_REMOTE_URL" \
    || die "invalid --admin-remote-url: $ADMIN_REMOTE_URL"
  [[ -n "$PROJECT" && "$DEPLOY" -eq 1 ]] || return 0
  [[ -n "$REMOTE_URL" ]] \
    || die "--remote-url is required for $PROJECT (the deploy user mirrors it; or --no-deploy)"
  if [[ -z "$ADMIN_REMOTE_URL" ]] && project_in_admin_mode; then
    die "$PROJECT is an admin repo: pass --admin-remote-url <admin repo URL or hub path> too (the deploy user" \
      "mirrors both: the code repo for tags and playbooks, the admin repo for the profile and approvals)"
  fi
}

project_conf_text() {
  local key
  printf '# agent-kit project (written by install.sh; use install.sh --update --project instead of editing).\n'
  for key in "${PROJECT_CONF_KEYS[@]}"; do printf '%s=%s\n' "$key" "$(option_value "$key")"; done
}

# Write projects/<name>.conf of every known project.
write_project_confs() {
  local name tmp
  local -a current=("$PROJECT" "$REMOTE_URL" "$ADMIN_REMOTE_URL" "$DEPLOY")
  install -d -m 0755 "$CONFIG_DIR/projects"
  for name in $(project_names); do
    select_project "$name"
    tmp="$(mktemp)"
    project_conf_text >"$tmp"
    install -m 0644 "$tmp" "$(project_conf_file "$name")"
    rm -f "$tmp"
    log "project: $(project_conf_file "$name")"
  done
  PROJECT="${current[0]}" REMOTE_URL="${current[1]}" ADMIN_REMOTE_URL="${current[2]}" DEPLOY="${current[3]}"
}

# <etc-dir>/deploy.yaml of an older install becomes deploy.d/<name>.yaml, with its token_file line. It only
# becomes active for a project that deploys.
migrate_deploy_config() {
  local old="$CONFIG_DIR/deploy.yaml" root name target
  [[ -f "$old" ]] || return 0
  root="$(yaml_value project_root "$old")"
  name="$(basename "$root")"
  if valid_project_name "$name"; then
    target="$(deploy_config_file "$name")"
    if [[ "${PROJECT_PATHS[$name]:-}" != "$root" || "${PROJECT_DEPLOYS[$name]:-0}" -ne 1 ]]; then
      target+=".disabled"
    fi
    install -d -m 0755 "$CONFIG_DIR/deploy.d"
    [[ -e "$target" ]] || install -m 0644 "$old" "$target"
  fi
  mv "$old" "$old.migrated"
  log "deploy config: $old is now ${target:-unused} (the old file is kept as $old.migrated)"
}

# Without its config agentkit-deploy refuses the project, also while others keep the sudo rule.
disable_deploy_config() {
  local config
  config="$(deploy_config_file "$1")"
  [[ -f "$config" ]] || return 0
  mv "$config" "$config.disabled"
  log "deploy: off for $1 ($config is now $config.disabled)"
}

# Everything root sets up for the current project: deploy config, state dir and ACLs, and its protection
# from the runner user.
setup_project() {
  local name
  resolve_project
  name="$(current_project_name)"
  log "== project: $name ($PROJECT)"
  STATE_DIR="$STATE_ROOT/$name"
  if [[ "$DEPLOY" -eq 1 ]]; then
    write_deploy_config
    prepare_state_dir
    grant_project_read
    grant_admin_hub_read
  else
    disable_deploy_config "$name"
  fi
  protect_project
  remove_stale_safe_directory
}

# --------------------------------------------------------------------------------------------------
# install.sh --add-project / --remove-project
# --------------------------------------------------------------------------------------------------

# Both work on the installed kit without replacing it, so this checkout must be the installed version.
require_installed_kit() {
  local current
  [[ -f "$CONFIG_DIR/install.conf" ]] || die "no $CONFIG_DIR/install.conf: run install.sh --system or --update first"
  current="$(current_kit_commit)"
  [[ "$current" == "$SAVED_KIT_COMMIT" ]] \
    || die "this checkout ($(short_commit "$current")) is not the installed version ($(short_commit "$SAVED_KIT_COMMIT")):" \
      "run install.sh --update first"
}

refuse_machine_options() {
  local key
  for key in "${SHOWN_OPTIONS[@]}"; do
    [[ "${OPTION_SOURCE[$key]:-}" != override ]] \
      || die "$key is an option of the whole install: change it with install.sh --update"
  done
}

add_project() {
  local name
  require_installed_kit
  refuse_machine_options
  resolve_project
  name="$(current_project_name)"
  [[ "${PROJECT_PATHS[$name]:-}" != "$PROJECT" ]] \
    || die "$name is already registered: change its options with install.sh --update --project $PROJECT"
  register_project
  check_project_options
  if [[ "$DEPLOY" -eq 1 ]]; then
    ensure_dependencies
    ensure_deploy_user
  fi
  setup_project
  write_sudoers
  write_project_confs
  log ""
  log "Project $name added. Next, as $ORCH_USER:"
  log "  - its token and webhooks in $CONFIG_DIR/agent.env (another variable name than the other projects' if"
  log "    the values differ: token_env in the profile)"
  log "  - agentkit-validate and agentkit-orchestrate --dry-run in $PROJECT"
  log "  - its own crontab lines"
  [[ "$DEPLOY" -eq 0 ]] || log "The deploy user $DEPLOY_USER needs read access to $REMOTE_URL."
}

remove_project() {
  local name="$1"
  require_installed_kit
  refuse_machine_options
  [[ -n "${PROJECT_PATHS[$name]:-}" ]] \
    || die "no project named '$name' (registered: $(project_names | tr '\n' ' '))"
  select_project "$name"
  disable_deploy_config "$name"
  forget_project "$name"
  DEPLOY=0 # with no project left, no deploy rule
  write_sudoers
  rm -f "$(project_conf_file "$name")"
  log ""
  log "Project $name removed from this install. Nothing of it was deleted; remove yourself what you don't need:"
  log "  - its crontab lines (crontab -e as $ORCH_USER): do this now, cron still starts it"
  log "  - $PROJECT, and its read ACL for $DEPLOY_USER if it had deploy"
  log "  - $RUNNER_ROOT/$name, $EXCHANGE_ROOT/$name, $STATE_ROOT/$name"
  log "  - $(deploy_config_file "$name").disabled"
}

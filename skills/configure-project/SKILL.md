---
name: configure-project
description: Interactive one-time setup of agent-kit for this project - proposes and fills .agents/profile.yaml and .agents/domain.md, bootstraps the deployment code, tries the commands, and walks the human through GitLab or GitHub, branch protection and Discord setup. Run it manually with /configure-project.
disable-model-invocation: true
allowed-tools:
  - "Read"
  - "Glob"
  - "Grep"
  - "Write"
  - "Edit"
  - "Bash(git status *)"
  - "Bash(git log *)"
  - "Bash(git branch *)"
  - "Bash(git remote *)"
  - "Bash(git rev-parse *)"
  - "Bash(ls *)"
  - "Bash(curl *)"
  - "Bash(jq *)"
---

# /configure-project

You are setting up agent-kit for this project **together with the human**. Work through the steps below in
order. After each step, say briefly what you did and what comes next.

## Ground rules for this session

- **Propose, never silently decide.** For every value, show your proposal and the evidence (file and line),
  then let the human confirm or correct it. Ask in small groups, not one giant questionnaire.
- **Never ask the human to write or edit Ansible.** Ask only plain infrastructure questions.
- **Secrets never enter the chat or the repo.** Don't ask the human to paste a token, password or webhook
  URL. Don't read `.env*` files or env files, and never print environment variables. Secrets live in env vars
  outside the repo (see the README for where the cron wrapper loads them) and, for deployments, in the
  vault files written by `agentctl secrets set`.
- **Commands only the human may run.** The project's `.claude/settings.json` denies Claude
  `agentkit-*` (except `agentkit-validate`), `git tag`, `glab`, `ansible*` and
  `agentctl approve-production`, `release`, `provision`, `secrets` and `infra-bootstrap` (deny rules beat any
  allow). Whenever a step needs one of them, ask the human to run it in this session with the `!` prefix (e.g.
  `! agentkit-infra-check`), then read the output together. Run `agentkit-validate` yourself; it only reads.
  You may also run the other `agentctl` commands yourself; the human is asked for permission each time.
- Write everything in English.
- Files you edit: `.agents/profile.yaml`, `.agents/domain.md`, and (step 8, if asked) `backlog/*.md`.
  Commit and push nothing yourself unless the human asks.

## Step 1: Inspect the codebase

Look for evidence of the stack and propose values for `stack`, `gate` and `build`:

- build and dependency files: e.g. Gradle or Maven build files, `package.json` and its lockfile,
  `pyproject.toml`, `go.mod`, `Cargo.toml`, and multi-module layouts;
- frameworks and UI libraries from the dependencies; the database from drivers, ORM, `docker-compose*.yml`
  services and migration folders (and their tool);
- test setup: unit test framework, end-to-end tool and its config, existing test folders;
- existing scripts (`package.json` scripts, Gradle tasks, `Makefile`, CI files such as `.gitlab-ci.yml` or `.github/workflows/`)
  that reveal the real install, build, lint, test and dev-server commands;
- code conventions (lint/format config, folder structure) for `stack.conventions`.
- design material: if `design/` holds code (HTML/CSS/JS mockups), check that the lint, format and test
  commands skip it (their ignore files or config) and propose the exclusion if not. Agents never edit
  `design/`, so a lint error there could never be fixed.

For an empty repository, ask what the human wants to build with and propose a coherent stack.

## Step 2: Ask in groups, always showing the proposal

Go through these groups, one at a time:

1. **Languages and frameworks:** `stack.languages`, `stack.backend.framework`, `stack.frontend.framework`,
   `stack.frontend.ui_library` (`none` where not applicable).
2. **Database:** `stack.database.engine`, `orm_or_driver`, `migrations`.
3. **Testing:** `stack.testing.unit`, `stack.testing.e2e`.
4. **Commands:** `stack.commands.install`, `build`, `lint`, `test_unit`, `test_e2e`, `dev_server`. They must
   be non-interactive and exit non-zero on failure. Also `stack.conventions` and `stack.forbidden` (propose
   e.g. "no new dependencies without architect approval").
5. **Gate:** `gate.steps` (names from `stack.commands`, in order; default `[lint, test_unit, test_e2e]`),
   `gate.timeout_minutes`.
   *Admin repo mode* (the profile has `admin_repo:`): the code is in `.agents/code/` (the orchestrator's clone)
   or wherever the human points you; read it there. Deploy works as in the in-repo mode: the playbooks
   (`deploy.playbook_dir`) live in the code repo, and the system install also needs `--admin-remote-url`.
6. **Release build:** `build.command` (use `{version}` where the version should be injected), `build.env`,
   `build.artifacts` (path globs + stable names). Propose what fits the stack, for example:
   - Spring Boot with Gradle: `./gradlew clean bootJar -Pversion={version}` -> `build/libs/*.jar` as `app.jar`;
   - Maven multi-module: `./mvnw -B clean package -Drevision={version}` -> `<module>/target/*.jar`;
   - Vite SPA or a static Next export: `pnpm install --frozen-lockfile && pnpm build` -> `dist/` or `out/` as `web`;
   - Next server build: `.next/` + `package.json` + the lockfile (and `public/`).
7. **Deployment (plain questions only):** which environments (default `staging` with `approval: auto` and
   `production` with `approval: human`); for each environment which servers (hostname or IP) and what runs on
   each (app, db, web); the OS and version; public domain per environment; TLS (`letsencrypt`, `provided`,
   `none`); the SSH user; anything special (behind a proxy/CDN, database on the same host, ...) for
   `runtime_notes`; external hosts the servers may download from (`deploy.download_allowlist`); the smoke check
   per environment (propose `curl -fsS https://<domain>/health` or the app's health URL); the vault password
   file path outside the repo; `deploy_os_user` (default `deploy`).
   `deploy.targets.hosts` is a map environment -> list of `{host, roles}`; `deploy.targets.domain` is a map
   environment -> hostname.
8. **Workflow and notifications:** `workflow.max_open_mrs`, `auto_rebase_open_mrs`,
   `auto_resume_on_backlog_edit`, `address_review_feedback`, `review_settle_minutes`,
   `mr_description` (how detailed task MRs are: `summary`, `goal` or `full`); `notifications.channel`
   (`discord`, `slack` or `none`), the env var names for the two webhooks, the Discord user ID or Slack member ID
   (step 7), event severities, daily summary time.
9. **Models and budget:** per-role models; `budget` thresholds, `usage_source` (`runs` for a
   claude.ai subscription; `none` for an API key or another provider), `max_qa_retries`, `max_developer_continues`, `max_turns` overrides,
   `agent_timeout_minutes`.

The git host fields (`forge` and its `gitlab` or `github` section) and the git identity are filled in
step 5.

## Step 3: Fill in the files and validate

1. Write the confirmed values into `.agents/profile.yaml`; keep the comments. Replace every `TODO`.
2. Fill `.agents/domain.md` with the human: product goal, user roles, business rules, glossary,
   prioritization principles, non-goals. Draft from what the code and README reveal, then let the human
   correct it. No `TODO` may remain.
3. Run `agentkit-validate`. Fix every reported field path and repeat until it passes.

## Step 3a: Deployment bootstrap

Only if `deploy.playbook_dir` doesn't exist yet or is empty:

1. Ask the human to run `! agentctl infra-bootstrap`. This orchestrator-side command runs the infra agent in
   bootstrap mode on a worktree branch `infra/bootstrap`. The agent generates the full Ansible set from the
   kit's reference roles (inventories, `deploy.yml`, `rollback.yml`, `provision.yml`, roles, templates,
   `secrets.schema.yml` and a plain-words `README.md`), adapted to the stack, the build artifacts and
   `deploy.targets`; `agentkit-infra-check` runs on it; then the command pushes the branch and opens a merge
   request for the human's review.
2. If it ends BLOCKED, read the open questions with the human, put the answers into the profile
   (`deploy.targets.runtime_notes` or the right field) and run it again.
3. Explain the merge request in plain words (what each playbook does, which secrets it expects). The human
   reviews and merges it.
4. After the merge: for every secret in `secrets.schema.yml`, the human runs
   `! agentctl secrets set <env> <name>` (prompts without echo; writes the encrypted vault and commits it),
   then `! agentctl secrets check <env>`.
5. Then `! agentctl provision staging --check` (review the diff together), then `! agentctl provision staging`
   (use the actual first environment name from the profile).
6. Offer production provisioning the same way, but never proceed without the human's explicit confirmation.

## Step 4: Try the commands

1. Run each `stack.commands` entry (install first; for `dev_server`, start it, check it responds, stop it).
   Report what works and fix the profile for what doesn't.
2. Ask the human to run `! agentctl gate --local` (full gate in a clean worktree, no commit status reported).
3. Ask the human to run `! agentctl build --trial` (builds `HEAD` into a temporary directory and lists the
   collected artifacts). Check that every `build.artifacts` entry matched.
4. Ask the human to run `! agentkit-infra-check` (if `playbook_dir` exists).
5. Summarize: a table of each check and its result.

## Step 5: Git host setup

Ask where the repository lives (`git remote -v` usually tells): GitLab or GitHub. Set `forge: gitlab` or
`forge: github` and keep only that host's section in the profile. Then follow 5A or 5B, and 6A or 6B.

### Step 5A: GitLab

1. Ask: GitLab.com or self-managed? Which tier (of the namespace on GitLab.com, or the instance license)?
   Set `gitlab.offering`, `host`, `tier`, `project_path` (from `git remote -v` if it points at GitLab).
2. **Self-managed:** call the version endpoint to confirm the host and detect the version:
   `curl -sS -H "PRIVATE-TOKEN: $GITLAB_TOKEN" https://<host>/api/v4/version` (use `api_protocol`). If TLS
   fails because of an internal CA, offer to set `gitlab.ca_cert` to the CA bundle path and retry with
   `--cacert <path>`.
3. **Recommend `auth_mode` from the matrix:**

   | Topic | GitLab.com Free | GitLab.com Premium/Ultimate | Self-managed (any tier) |
   |---|---|---|---|
   | Agent identity | `bot_user`: a dedicated GitLab account with a personal access token (project access tokens need Premium/Ultimate on GitLab.com) | `project_token` recommended (`bot_user` also works) | `project_token` recommended |
   | E-mail for MR events | sent by GitLab.com | sent by GitLab.com | only if the instance has SMTP configured |
   | TLS | public CA | public CA | may need `ca_cert` |

4. **Walk through creating the token:**
   - `project_token`: Project -> Settings -> Access tokens -> Add new token; role **Developer**; scopes
     **`api` and `write_repository`** (both are needed: `write_repository` for git over HTTPS, `api` for merge
     requests, comments and commit statuses); set an **expiry date**.
   - `bot_user`: create a dedicated GitLab account (never the human's own account), add it to the project
     with the **Developer** role, sign in as it and create a personal access token with **`api` and
     `write_repository`** scopes and an **expiry date**. Set `gitlab.bot_username`.
   - The human stores the token in the env var named by `gitlab.token_env` (outside the repo) and makes it
     available to this session; it is never pasted into the chat.
5. **Check access** with curl (add `--cacert <ca_cert>` when set; never echo the token):
   - `GET /api/v4/personal_access_tokens/self`: scopes include `api` and `write_repository`, `expires_at` is set;
   - `GET /api/v4/user`: the agent identity (note its ID);
   - `GET /api/v4/projects/<url-encoded project_path>`: the project is reachable (note its ID);
   - `GET /api/v4/projects/<id>/members/all/<agent user id>`: `access_level` is 30 (Developer);
   - `GET /api/v4/users?username=<human_reviewer>`: the reviewer exists; ask for `human_reviewer` first.
6. **Commit status test on a throwaway branch:** `POST /projects/<id>/repository/branches`
   (`branch=agentkit-status-test`, `ref=<default branch>`), then
   `POST /projects/<id>/statuses/<sha>` with `state=success`, `ref=agentkit-status-test`,
   `name=agentkit/token-test`, `description=agent-kit token test`; expect HTTP 201. Then delete the branch
   (`DELETE /projects/<id>/repository/branches/agentkit-status-test`).
7. Set `git.agent_name` and `git.agent_email` (the e-mail every agent commit uses; it must differ from the
   human's own git e-mail, because it is how agent commits are told apart). Run
   `agentkit-validate` again.

### Step 5B: GitHub

1. Ask: github.com or GitHub Enterprise Server? Set `github.host` (`github.com` or the server's host name)
   and `github.repository` (`owner/name`, from `git remote -v`). Ask for `human_reviewer` (the human's
   GitHub username).
2. **Enterprise Server only:** confirm the host with `curl -sS https://<host>/api/v3/meta`. If TLS fails
   because of an internal CA, offer to set `github.ca_cert` to the CA bundle path and retry with
   `--cacert <path>`.
3. **Agent account:** a dedicated GitHub account for the agents, never the human's own (GitHub cannot
   request a review from a pull request's author, and agent commits must be told apart). Add it to the
   repository with the **Write** role (organization: a team or direct access; personal repository: invite
   it as a collaborator) and accept the invitation as the agent account. Set `github.bot_username`.
4. **Walk through creating the token** as the agent account, with an **expiry date**:
   - **Repository owned by an organization:** a fine-grained personal access token. Resource owner: the
     organization (an owner may have to allow or approve fine-grained tokens). Repository access: only this
     repository. Permissions: **Contents** read and write, **Pull requests** read and write, **Commit
     statuses** read and write (Metadata read is added automatically).
   - **Repository owned by a personal account:** fine-grained tokens of a collaborator cannot reach it, so
     use a classic token with only the **`repo`** scope.
   - **Never grant Workflows** (fine-grained) or the **`workflow`** scope (classic). Without it GitHub refuses
     any push that adds or changes a workflow file, so an agent branch can never run code with the
     repository's secrets. agent-kit also refuses to push such branches.
   - The human stores the token in the env var named by `github.token_env` (outside the repo) and makes it
     available to this session; it is never pasted into the chat.
5. **Check access** with curl against the API base (`https://api.github.com`, or
   `https://<host>/api/v3`; add `--cacert <ca_cert>` when set; headers
   `Authorization: Bearer $GITHUB_TOKEN` and `Accept: application/vnd.github+json`; never echo the token):
   - `GET /user`: `login` is `bot_username`. The response header `github-authentication-token-expiration`
     shows the expiry; it must be present;
   - classic token only: the `x-oauth-scopes` response header lists `repo` and not `workflow`;
   - `GET /repos/<owner>/<name>`: reachable, `permissions.push` is `true` and `permissions.admin` is `false`;
   - `GET /repos/<owner>/<name>/collaborators/<human_reviewer>`: HTTP 204 (the reviewer can be requested).
6. **Commit status test on a throwaway branch:** read the default branch head
   (`GET /repos/<owner>/<name>/git/ref/heads/<default branch>`), create
   `POST /repos/<owner>/<name>/git/refs` with `ref=refs/heads/agentkit-status-test` and that `sha`, then
   `POST /repos/<owner>/<name>/statuses/<sha>` with `state=success`, `context=agentkit/token-test`,
   `description=agent-kit token test`; expect HTTP 201. Then delete the branch
   (`DELETE /repos/<owner>/<name>/git/refs/heads/agentkit-status-test`).
7. Set `git.agent_name` and `git.agent_email`. Suggest the agent account's noreply address
   (`<id>+<login>@users.noreply.github.com`, with the `id` from `GET /user`) so commits link to it; it must
   differ from the human's own git e-mail, because it is how agent commits are told apart. Run
   `agentkit-validate` again.

## Step 6A: GitLab project settings

Walk the human through these (Settings -> Repository, and Settings -> Merge requests):

1. **Protect the default branch:** "Allowed to merge" and "Allowed to push and merge" = Maintainers only;
   force push off. The agent identity is a Developer, so it can push only its own `feat/*`, `release/*` and
   `infra/*` branches and can never change the default branch. Production approvals rely on this.
2. **Protect tags `v*`:** "Allowed to create" = Maintainers. Explain: release tags are created by
   `agentctl release tag <version>`, which the human runs with their own credentials after merging the
   release merge request. Alternatively a separate Maintainer-level token, kept where the agents can never
   read it, lets the orchestrator tag by itself; recommend the manual step.
3. **"Pipelines must succeed"** (Merge checks): explain how it interacts with the gate on this instance:
   - External commit statuses (the gate's `gate.status_name`) create an external pipeline that counts for
     this check, so a red gate blocks the merge.
   - If a commit has **no pipeline at all**, the merge is **blocked**. With the check enabled, every merge
     request needs a status, including the human's own (e.g. backlog edits): either run
     `agentctl gate <ref>` for them (it reports a status) or commit backlog edits directly to the default
     branch as a Maintainer.
   - Merge request pipelines take precedence over branch pipelines and external statuses: if the project
     still has a `.gitlab-ci.yml` that creates merge request pipelines, their result decides instead of the
     gate. Check for one.
   Confirm the behavior on this GitLab version (step 5A's `/api/v4/version`) with the throwaway-branch test or a
   first real merge request, then suggest enabling the check if it honors the external status.

## Step 6B: GitHub repository settings

Walk the human through these (Settings -> Rules -> Rulesets, and Settings -> General):

1. **Ruleset for the default branch** (target: the default branch; enforcement: active):
   - **Require a pull request before merging**, **Require status checks to pass** with the gate's
     `gate.status_name` (it appears after the first status, e.g. from step 5B's status test), **Block force pushes** and
     **Restrict deletions**.
   - **Bypass list: the human only** (or the Repository admin role). `agentctl approve-production`,
     `agentctl secrets set` and the human's own backlog edits commit straight to the default branch with
     the human's credentials, so the human must be able to push there. The agent account has the Write role
     and is never on the bypass list, so it can push only its own `feat/*`, `release/*` and `infra/*`
     branches. Production approvals rely on this.
   - On a plan without rulesets for private repositories, use classic branch protection with the same
     settings, and leave "Do not allow bypassing the above settings" off so the human, as an admin, can
     still push.
2. **Ruleset for tags `v*`:** **Restrict creations**, **Restrict updates** and **Restrict deletions**, with
   the human on the bypass list. Release tags are created by `agentctl release tag <version>`, which the
   human runs with their own credentials after merging the release pull request.
3. **General -> Pull Requests:** allow **merge commits** and/or **squash merging**, and turn **rebase merging
   off**: a production approval counts only from commits on the default branch's first-parent chain, and
   rebase merging puts agent commits on that chain like a fast-forward. Turn on **Automatically delete head
   branches** (GitLab deletes the source branch per merge request; GitHub only has this repository
   setting).
4. **Required checks and the human's own pull requests:** with the gate status required, a pull request
   without it cannot merge. For the human's own pull requests, run `agentctl gate <ref>` (it reports the
   status) or commit directly to the default branch through the bypass.
5. **Existing GitHub Actions:** workflows that run on `push` or `pull_request` also run for agent branches,
   with the workflow files as they are on the branch, which agents cannot change. Decide whether their
   checks should also be required. Agent-kit itself does not need Actions.

## Step 7: Discord or Slack

Ask which one the human uses (`notifications.channel`). For Discord, walk through these steps
(docs/integrations.md has the same list):

1. Create two channels, e.g. `#agent-alerts` and `#agent-log`.
2. For each: Edit Channel -> Integrations -> Webhooks -> New Webhook -> Copy Webhook URL.
3. Store the URLs in the env vars named by `notifications.discord.alerts_webhook_env` and `log_webhook_env`,
   outside the repo. Never paste them into the chat.
4. Get the human's user ID: User Settings -> Advanced -> Developer Mode on; then right-click their own name ->
   Copy User ID. Put it into `notifications.discord.mention_user_id`.
5. On the phone, set `#agent-alerts` notifications to "All Messages".
6. Send one test message per severity with curl (`-H 'Content-Type: application/json'`, embed with a title and
   a colour per severity): `critical` and `high` to the alerts webhook with
   `"content": "<@USER_ID>"` and `"allowed_mentions": {"users": ["USER_ID"]}`; `normal` to the alerts webhook
   without a mention; `low` to the log webhook. Reference the webhook only as `"$ENV_VAR_NAME"` in the
   command, never expand or print it.
7. Ask the human to confirm that the critical message pinged their phone.

For Slack, walk through docs/integrations.md "Slack setup": two channels, a Slack app with one incoming webhook
per channel, the URLs in the env vars named by `notifications.slack.alerts_webhook_env` and `log_webhook_env`
(never pasted into the chat), and the member ID (`U...`) in `notifications.slack.mention_user_id`. Then send one
test message per severity with curl (`-H 'Content-Type: application/json'`), each with
`"attachments": [{"color": "#RRGGBB", "blocks": [...]}]` (critical `#E53935`, high `#FB8C00`, normal `#FDD835`,
low `#9E9E9E`): `critical` and `high` to the alerts webhook with `"text": "<@MEMBER_ID> test"`, `normal` to the
alerts webhook without a mention, `low` to the log webhook. Reference the webhook only as `"$ENV_VAR_NAME"`,
never expand or print it. Ask the human to confirm that the critical message pinged their phone.

## Step 8: First backlog tasks

If `backlog/` has no task files (only `README.md` and `task.md`), offer to help the human write the first few
tasks, or to convert a list they paste in. One file per task `backlog/T-0001-short-slug.md` following
`backlog/README.md`; new tasks get `status: idea` unless the human approves them as `todo`. Then run
`agentkit-validate` one last time.

## Finish

Summarize what is configured, what failed or was skipped, and the next steps: commit and push the profile,
`domain.md` and backlog (the human does this), install the crontab lines from the README, and
`agentctl status` to watch the first run.

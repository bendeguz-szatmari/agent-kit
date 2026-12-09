---
name: configure-project
description: Interactive one-time setup of agent-kit for this project - proposes and fills .agents/profile.yaml and .agents/domain.md, bootstraps the deployment code, tries the commands, and walks the human through GitLab, branch protection and Discord setup. Run it manually with /configure-project.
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
- **Commands only the human may run.** The project's `.claude/settings.json` denies Claude `agentctl`,
  `agentkit-*`, `git push`, `git tag`, `glab` and `ansible*` (deny rules beat any allow). Whenever a step
  needs one of them, ask the human to run it in this session with the `!` prefix (e.g.
  `! agentkit-validate`), then read the output together.
- Write everything in English.
- Files you edit: `.agents/profile.yaml`, `.agents/domain.md`, and (step 8, if asked) `backlog/*.md`.
  Commit nothing yourself unless the human asks; pushing is always the human's job.

## Step 1: Inspect the codebase

Look for evidence of the stack and propose values for `stack`, `gate` and `build`:

- build and dependency files: e.g. Gradle or Maven build files, `package.json` and its lockfile,
  `pyproject.toml`, `go.mod`, `Cargo.toml`, and multi-module layouts;
- frameworks and UI libraries from the dependencies; the database from drivers, ORM, `docker-compose*.yml`
  services and migration folders (and their tool);
- test setup: unit test framework, end-to-end tool and its config, existing test folders;
- existing scripts (`package.json` scripts, Gradle tasks, `Makefile`, CI files such as `.gitlab-ci.yml`)
  that reveal the real install, build, lint, test and dev-server commands;
- code conventions (lint/format config, folder structure) for `stack.conventions`.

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
   `auto_resume_on_backlog_edit`; `notifications.channel`, the env var names for the two webhooks, the
   Discord user ID (step 7), event severities, daily summary time.
9. **Models and budget:** per-role models; `budget` thresholds, `usage_source` (`statusline`, or `none` if
   usage data never arrives in headless runs, see the README), `max_qa_retries`, `max_turns` overrides,
   `agent_timeout_minutes`.

GitLab and git identity fields are filled in step 5.

## Step 3: Fill in the files and validate

1. Write the confirmed values into `.agents/profile.yaml`; keep the comments. Replace every `TODO`.
2. Fill `.agents/domain.md` with the human: product goal, user roles, business rules, glossary,
   prioritization principles, non-goals. Draft from what the code and README reveal, then let the human
   correct it. No `TODO` may remain.
3. Ask the human to run `! agentkit-validate`. Fix every reported field path and repeat until it passes.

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
2. Ask the human to run `! agentctl gate --local` (full gate in a clean worktree, no GitLab reporting).
3. Ask the human to run `! agentctl build --trial` (builds `HEAD` into a temporary directory and lists the
   collected artifacts). Check that every `build.artifacts` entry matched.
4. Ask the human to run `! agentkit-infra-check` (if `playbook_dir` exists).
5. Summarize: a table of each check and its result.

## Step 5: GitLab setup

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
   human's own git e-mail, because it is how agent commits are told apart). Ask the human to run
   `! agentkit-validate` again.

## Step 6: GitLab project settings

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
   Confirm the behavior on this GitLab version (step 5's `/api/v4/version`) with the throwaway-branch test or a
   first real merge request, then suggest enabling the check if it honors the external status.

## Step 7: Discord

Walk through these steps (the README has the same list):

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

## Step 8: First backlog tasks

If `backlog/` has no task files (only `README.md` and `task.md`), offer to help the human write the first few
tasks, or to convert a list they paste in. One file per task `backlog/T-0001-short-slug.md` following
`backlog/README.md`; new tasks get `status: idea` unless the human approves them as `todo`. Then ask the
human to run `! agentkit-validate` one last time.

## Finish

Summarize what is configured, what failed or was skipped, and the next steps: commit and push the profile,
`domain.md` and backlog (the human does this), install the crontab lines from the README, and
`agentctl status` to watch the first run.

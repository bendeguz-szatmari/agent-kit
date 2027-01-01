# `agentctl` reference

All commands accept `--project <path>` (by default the git root of the cwd) and `--dry-run`.

| Command | What it does |
|---|---|
| `agentctl new "<title>" [--no-edit]` | creates `backlog/T-NNNN-<slug>.md` (status `idea`) and opens `$EDITOR` |
| `agentctl status [<id>] [--all]` | first line: is the pipeline paused, or waiting for a usage limit. Then the open tasks: running, in review, blocked, needs_human, not started; then releases and interrupted deploys. Stopped and not started tasks show which dependencies they wait for. Merged, dropped and `idea` tasks are only counted; `--all` (or `agentctl status all`) lists them too. With an ID: runs, gate runs and the blocked reason |
| `agentctl resume <id> [--force]` | resumes a blocked or needs_human task from its step. Refuses while a task in its `depends_on` is not done, or when the default branch conflicts with the task branch; `--force` resumes anyway |
| `agentctl resume release <version>` | resumes a `build_failed` / `deploy_failed` release |
| `agentctl retry <id> [--yes]` | restarts from planning and discards the branch (asks for confirmation) |
| `agentctl drop <id> [--yes]` | sets `status: dropped` in the backlog file, commits and pushes as you, closes the MR |
| `agentctl promote <milestone-or-id>... [--yes]` | sets `status: todo` on the given `idea` tasks (a milestone means all of its `idea` tasks), shows them, asks, then commits and pushes as you on the default branch. Named tasks that are not `idea` are skipped |
| `agentctl report [<milestone>] [--post] [--out FILE]` | Markdown progress per milestone (all by default): tasks, acceptance criteria with QA results, release state, and the staging checklist. `--out` writes a file, `--post` also sends a compact summary to the Discord log channel |
| `agentctl usage [<id>] [--days N] [--json] [--out FILE]` | where the agents' time and money went in the last 7 days (or N): cost and time per role and task, how long merged tasks waited, runs cut off by limits, timeouts, failed gates, agent runs for rebases (recorded from this version on), repeated reads, denied and slow commands. Reads the database and the run logs; shows command names and file paths, never prompts, agent text or full command lines |
| `agentctl pause` / `unpause` | creates or removes `.agents/state/paused` |
| `agentctl release tag <version> [--yes]` | tags the merged release commit, pushes the tag, creates the release on GitLab or GitHub |
| `agentctl approve-production <version> [--yes]` | commits the production approval file as you |
| `agentctl gate [--local] [<ref>]` | runs the gate. `--local` does not report a commit status |
| `agentctl build --trial [<ref>]` | trial build into a temp directory. Lists the artifacts, stores nothing |
| `agentctl artifacts` | stored artifacts, checksums, where each one is deployed, and interrupted deploys |
| `agentctl secrets list\|check <env>` | names that are set / missing according to `secrets.schema.yml`. Values are never shown |
| `agentctl secrets set <env> <name>` | prompts without echo, encrypts as the deploy user (`sudo -u deploy ansible-vault`), commits `vault.yml` and `vault.index`, pushes |
| `agentctl provision <env> [--check] [--ref R] [--yes]` | `provision.yml` from the latest tag (or `--ref` on the default branch). Always shows `--check --diff` first. Production asks you to type the environment name. Records the result in SQLite |
| `agentctl infra-bootstrap` | runs the infra agent in bootstrap mode and opens the `infra/bootstrap` MR |
| `agentctl logs <id>` | lists a task's log files |
| `agentctl pm` | prints the pm decision as JSON |
| `agentctl db init\|migrate` | creates or migrates the SQLite schema |

Other entry points: `agentkit-validate`, `agentkit-orchestrate [--dry-run] [-v]`, `agentkit-summary
[--dry-run]`, `agentkit-infra-check`, and `agentkit-deploy
check|run|smoke|rollback|provision <project> <env> ...` (the project's directory name). Exit
codes: 0 = success or nothing to do, 1 = handled failure, 2 = configuration error.

`agentctl secrets set` and `agentctl provision` run `sudo -u deploy ...`, so **your** account needs
general sudo rights, or you run them as the deploy user. The runner user's sudoers rule does not cover
`provision` or `ansible-vault`.

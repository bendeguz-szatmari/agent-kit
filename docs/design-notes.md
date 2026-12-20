# Design notes

## Differences from the original specification

| Spec | Reality and decision |
|---|---|
| deny + narrow allow for the deployer's sudo call | deny always beats allow, and Bash rules match text. Replaced by the `agentkit-guard` hook plus the OS boundary (sudoers, deploy user) |
| per-agent deny rules | permission rules can't be scoped per subagent. The guard keys on `AGENTKIT_ROLE` |
| `tools: Bash(git *)` in agent frontmatter | `tools:` lists bare tool names. Command limits live in the guard |
| `api_retry` → `retry_after` | the field is `retry_delay_ms`. `pause_until = now + retry_delay_ms` |
| statusline gives usage headless | not invoked in `-p` (verified). Hence `budget.usage_source`, default `none` |
| release-manager runs `glab mr create` | no agent gets `glab`. The orchestrator opens every MR over REST |
| deploy history in SQLite | the deploy user can't trust files the agent writes. `agentkit-deploy` writes its own state dir (`/var/lib/agentkit/<project>/`) and the orchestrator ingests it |
| project root of `agentkit-deploy` | pinned in root-owned `/etc/agentkit/deploy.yaml` under sudo |
| `secrets check` reads the vault | the orchestrator user can't decrypt it. `agentctl secrets set` maintains a names-only `vault.index` |
| infra bootstrap from the skill | `agentctl infra-bootstrap` (the skill can't run the agent or push itself) |
| syntax check with the real vault | a dummy vault generated from `secrets.schema.yml` with a throwaway password, in a temp copy |

## Future extensions

- **Stacked MRs:** branch a task from another open agent MR instead of waiting for its merge. Currently
  out of scope, and the rebase logic assumes MRs based on the default branch.
- **Containerized builds:** run `build.command` (and the gate) inside a pinned toolchain image for
  reproducible artifacts. The manifest would then record the image digest.
- **Rootless Docker:** projects whose tests need containers (Testcontainers, Compose services) get a
  rootless daemon owned by `agentkit-runner`, the user that runs the agents, the gate and the build. Never
  the orchestrator's: a daemon reachable by the runner would expose the orchestrator's files and token.
  `install.sh --system` sets it up by default (packages, subuid/subgid range, lingering, `DOCKER_HOST` in
  the runner's `env_file`, a memory limit, a configurable data directory); `--no-docker` skips it, and a
  host without systemd gets a warning instead of a failure. To settle: cleanup of old containers and
  images, and a health check that tells "Docker unreachable" apart from failing tests.
- **Samples for backlog tasks:** a documented place for reference material such as an HTML/CSS/JS mockup or
  a screenshot: `backlog/samples/<task id>/`, linked from a `## Samples` section of the task that says what is
  binding (layout, texts, behaviour) and what is only illustration. The agents read a sample as a
  reference and never copy its code or dependencies unchecked. Needs: the task template, `agentctl new`,
  the po/architect/developer/qa prompts, a check for missing files and a size limit in
  `agentkit-validate`, and samples kept out of lint and builds.
- **Agent SDK runner:** `agents.py` hides the CLI behind the `AgentRunner` protocol. A runner built on the
  Claude Agent SDK for Python can replace `ClaudeCliRunner` without changing the orchestrator.
- **Other notification channels:** Telegram, Slack or ntfy, as new implementations of the channel
  interface in `notify.py`.
- **GitHub App authentication:** short-lived installation tokens instead of a personal access token of an
  agent account, minted before each run. The forge interface in `agentkit/forge/` and the `x-access-token`
  git username already fit it.

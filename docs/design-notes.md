# Design notes

## Differences from the original specification

| Spec | Reality and decision |
|---|---|
| deny + narrow allow for the deployer's sudo call | deny always beats allow, and Bash rules match text. Replaced by the `agentkit-guard` hook plus the OS boundary (sudoers, deploy user) |
| per-agent deny rules | permission rules can't be scoped per subagent. The guard keys on `AGENTKIT_ROLE` |
| `tools: Bash(git *)` in agent frontmatter | `tools:` lists bare tool names. Command limits live in the guard |
| `api_retry` → `retry_after` | the field is `retry_delay_ms`. A used-up subscription limit comes as a `rate_limit_event` with `status: rejected` and `resetsAt`, which sets `pause_until` |
| statusline gives usage headless | not invoked in `-p` (verified). The runs' own `rate_limit_event`s do, hence `budget.usage_source: runs` |
| release-manager runs `glab mr create` | no agent gets `glab`. The orchestrator opens every MR over REST |
| deploy history in SQLite | the deploy user can't trust files the agent writes. `agentkit-deploy` writes its own state dir (`/var/lib/agentkit/<project>/`) and the orchestrator ingests it |
| project root of `agentkit-deploy` | pinned in root-owned `/etc/agentkit/deploy.d/<project>.yaml` under sudo; the caller names only the project |
| `secrets check` reads the vault | the orchestrator user can't decrypt it. `agentctl secrets set` maintains a names-only `vault.index` |
| infra bootstrap from the skill | `agentctl infra-bootstrap` (the skill can't run the agent or push itself) |
| syntax check with the real vault | a dummy vault generated from `secrets.schema.yml` with a throwaway password, in a temp copy |

## Future extensions

- **Stacked MRs:** branch a task from another open agent MR instead of waiting for its merge. Currently
  out of scope, and the rebase logic assumes MRs based on the default branch.
- **Containerized builds:** run `build.command` (and the gate) inside a pinned toolchain image for
  reproducible artifacts. The manifest would then record the image digest.
- **Agent SDK runner:** `agents.py` hides the CLI behind the `AgentRunner` protocol. A runner built on the
  Claude Agent SDK for Python can replace `ClaudeCliRunner` without changing the orchestrator.
- **Other notification channels:** Telegram or ntfy, as a renderer plus `WebhookChannel` in `notify.py`, like
  Discord and Slack.
- **GitHub App authentication:** short-lived installation tokens instead of a personal access token of an
  agent account, minted before each run. The forge interface in `agentkit/forge/` and the `x-access-token`
  git username already fit it.

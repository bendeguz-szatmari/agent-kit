# GitLab, Discord and rate limits

## GitLab offering and tier matrix

| Topic | GitLab.com Free | GitLab.com Premium/Ultimate | Self-managed (any tier) |
|---|---|---|---|
| Agent identity | `bot_user`: a dedicated account, Developer role, **personal** access token (project access tokens need Premium/Ultimate on .com) | `project_token` recommended (`bot_user` also works) | `project_token` recommended (available on every tier) |
| Token scopes | `api` + `write_repository`, expiry date | same | same |
| MR e-mails | sent by GitLab.com | sent by GitLab.com | only if the instance has SMTP configured |
| TLS | public CA | public CA | may need `gitlab.ca_cert` |

- **Why both scopes:** `api` covers REST (MRs, notes, statuses, tags, releases). `write_repository` is
  needed for git-over-HTTPS pushes with a project token.
- **How pushes authenticate:** over HTTPS through `GIT_ASKPASS=agentkit-askpass`, which prints the token
  from `token_env`. The token is never written to argv or to disk. SSH remotes work unchanged.
- **The kit doesn't depend on `glab`.** The orchestrator uses REST for MRs, comments, statuses, tags,
  releases and user lookup.

**"Pipelines must succeed"** (Settings, then Merge requests, then Merge checks):

- External commit statuses create an external pipeline, and that pipeline **counts**. A red gate blocks
  the merge.
- A commit with **no pipeline at all blocks** the merge. Your own MRs then need a status:
  `agentctl gate <ref>` posts one. Or commit backlog edits directly to the default branch.
- **Merge request pipelines take precedence** over branch and external pipelines. If a `.gitlab-ci.yml`
  still creates MR pipelines, their result decides instead of the gate.

Confirm this behavior on your instance (step 6 of [`/configure-project`](configure.md#configure-project)) before you enable the check.

## Discord setup

1. Create two channels, e.g. `#agent-alerts` and `#agent-log`.
2. For each channel: Edit Channel, then Integrations, then Webhooks, then New Webhook, then **Copy
   Webhook URL**.
3. Put the URLs in `/etc/agentkit/agent.env` as `DISCORD_WEBHOOK_ALERTS` and `DISCORD_WEBHOOK_LOG` (or
   whatever names the profile uses). They are secrets: never put them in the repo.
4. Your user ID: User Settings, then Advanced, then **Developer Mode** on. Then right-click your name and
   choose **Copy User ID**. Put it in `notifications.discord.mention_user_id`.
5. On your phone, set `#agent-alerts` notifications to **All Messages**.

Routing:

| Severity | Channel | Mention | Color |
|---|---|---|---|
| `critical` | alerts | yes | red |
| `high` | alerts | yes | orange |
| `normal` | alerts | no | yellow |
| `low` | log | no | grey |

- Mentions use `allowed_mentions`, so only you get pinged.
- The same event for the same subject is sent at most once per 6 hours.
- On HTTP 429 the notifier waits `retry_after` once and retries.
- Notification errors never fail the pipeline.
- The channel logic sits behind one interface (`notify.py`). `notifications.channel: none` turns
  notifications off.

## Rate limits and the `pm` data source

`pm.py` makes the resource decisions without an LLM: `normal`, `qa_only` or `stop`, plus the model for
each role. Run `agentctl pm` to see it.

- **`budget.usage_source: none`** (the default). This was verified on Claude Code 2.1.341: the
  statusline command is **not invoked during `claude -p`**, and the stream-json output has no rate-limit
  fields unless an `api_retry` event occurs. With `none`, pm ignores usage percentages and relies on the
  fallback:
  - When a run's stream contains an `api_retry` event with `error: rate_limit`, `agents.py` writes
    `now + retry_delay_ms` to `.agents/state/pause_until`.
  - Every later run stops until that time has passed.
- **`budget.usage_source: statusline`** is opt-in, for people who keep an interactive Claude Code
  session open:
  - `agentkit-statusline` (configured as the `statusLine` command in `.claude/settings.json`) writes
    `rate_limits.five_hour` / `seven_day` `used_percentage` and `resets_at` to
    `.agents/state/usage.json`.
  - `rate_limits` is present **only for claude.ai subscribers** (Pro/Max), and only refreshes while a
    session is rendering a statusline.
  - If `usage.json` is missing or older than **30 minutes**, pm switches to `qa_only`: no new tasks, only
    QA and fixes. If you enable `statusline` but use Claude Code only occasionally, the pipeline will
    mostly sit in `qa_only`.
  - With fresh data the thresholds apply:
    - weekly >= `weekly_downgrade_dev_at`: the developer model drops to sonnet
    - weekly >= `weekly_qa_only_at`: `qa_only`
    - weekly >= `weekly_stop_at` or 5-hour >= `five_hour_stop_at`: `stop`
- **Builds and deploys** ignore `qa_only`, because they use little or no quota. They still respect `stop`
  and `paused`.

# Git hosts, Discord, Slack and rate limits

The profile names the host with `forge: gitlab` or `forge: github` and has only that host's section.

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

Confirm this behavior on your instance (step 6A of [`/configure-project`](configure.md#configure-project)) before you enable the check.

## GitHub

| Topic | github.com | GitHub Enterprise Server |
|---|---|---|
| Agent identity | a dedicated account (`bot_username`) with the **Write** role, never your own | same |
| Token, repository of an organization | fine-grained: this repository only; Contents, Pull requests and Commit statuses read and write; expiry date | same |
| Token, repository of a personal account | classic, `repo` scope only (a collaborator's fine-grained token cannot reach it); expiry date | same |
| API | `https://api.github.com` | `https://<host>/api/v3` |
| TLS | public CA | may need `github.ca_cert` |

- **Never grant Workflows** (fine-grained) or **`workflow`** (classic). GitHub runs the workflows of a pushed
  branch, with the repository's secrets, before anyone reviews them. Without the permission GitHub refuses
  any push that adds or changes a workflow file. agent-kit also never pushes an agent branch that touches
  `.github/workflows/` or `.github/actions/`; the task goes to `needs_human`.
- **How pushes authenticate:** the same `agentkit-askpass` as on GitLab, with the username
  `x-access-token`.
- **The gate status** is a commit status whose context is `gate.status_name`. GitHub has no `running`
  state, so a running gate shows as pending; descriptions are cut to 140 characters.
- **Reviewer:** each new pull request requests a review from `human_reviewer`. If GitHub refuses (the
  reviewer is not a collaborator), the refusal is logged and the pull request stays open. The agent
  account must not be `human_reviewer`, because GitHub can't request a review from a pull request's
  author.
- **Rate limits:** a call that hits a rate limit is retried after the wait GitHub asks for, up to 60
  seconds and three attempts. A longer wait fails the call, and the next run tries again.
- **The kit doesn't depend on `gh`,** and agents may not call it.

**Repository settings** (step 6B of [`/configure-project`](configure.md#configure-project)):

- A **ruleset for the default branch**: require a pull request, require the gate status, block force
  pushes, restrict deletions. Put **only you** on the bypass list: `agentctl approve-production`,
  `agentctl secrets set` and your own backlog edits push straight to the default branch with your
  credentials. The agent account is never on it.
- A **ruleset for `v*` tags** (restrict creation, update and deletion; you on the bypass list).
  `agentctl release tag` creates the tag with your credentials.
- **Merge commits or squash, no rebase merging** (see [Security model](security.md)), and **Automatically
  delete head branches** on, because GitHub has no per-PR "delete source branch" option.
- With the gate status required, your own pull requests need one too: run `agentctl gate <ref>`, or
  commit directly to the default branch through the bypass.

## Discord setup

1. Create two channels, e.g. `#agent-alerts` and `#agent-log`.
2. For each channel: Edit Channel, then Integrations, then Webhooks, then New Webhook, then **Copy
   Webhook URL**.
3. Put the URLs in `/etc/agentkit/agent.env` as `DISCORD_WEBHOOK_ALERTS` and `DISCORD_WEBHOOK_LOG` (or
   whatever names the profile uses). They are secrets: never put them in the repo.
4. Your user ID: User Settings, then Advanced, then **Developer Mode** on. Then right-click your name and
   choose **Copy User ID**. Put it in `notifications.discord.mention_user_id`.
5. On your phone, set `#agent-alerts` notifications to **All Messages**.

## Slack setup

Set `notifications.channel: slack` in the profile.

1. Create two channels, e.g. `#agent-alerts` and `#agent-log`.
2. Create a Slack app for the workspace (api.slack.com/apps, then **Create New App**, then **From
   scratch**). In **Incoming Webhooks**, turn them on, then **Add New Webhook to Workspace** once per
   channel and copy each **Webhook URL**.
3. Put the URLs in `/etc/agentkit/agent.env` as `SLACK_WEBHOOK_ALERTS` and `SLACK_WEBHOOK_LOG` (or
   whatever names `notifications.slack.*_webhook_env` uses). They are secrets: never put them in the repo.
4. Your member ID: click your profile picture, then **Profile**, then the **⋮** menu, then **Copy member
   ID** (it starts with `U`). Put it in `notifications.slack.mention_user_id`.
5. On your phone, set `#agent-alerts` notifications to **All new messages**.

The message text is the title, preceded by your mention on `critical` and `high`. The description, fields
and footer follow in an attachment colored by severity. Text from the pipeline is escaped, so it cannot
ping anyone or form links, and links do not unfurl.

Routing (Discord and Slack):

| Severity | Channel | Mention | Color |
|---|---|---|---|
| `critical` | alerts | yes | red |
| `high` | alerts | yes | orange |
| `normal` | alerts | no | yellow |
| `low` | log | no | grey |

- Mentions use `allowed_mentions`, so only you get pinged.
- The same event for the same subject is sent at most once per 6 hours. Stops are the exception: every time a task
  needs you, an agent MR is closed without merging, or a release fails, you get a message.
- On HTTP 429 the notifier waits `retry_after` once and retries.
- Notification errors never fail the pipeline.
- The channel logic sits behind one interface (`notify.py`). `notifications.channel: none` turns
  notifications off.

## Rate limits and the `pm` data source

`pm.py` makes the resource decisions without an LLM: `normal`, `qa_only` or `stop`, plus the model for
each role. Run `agentctl pm` to see it.

- **A reached limit always pauses the pipeline**, with every `usage_source`. When Claude rejects a request
  because the 5-hour or weekly limit is used up, agent-kit writes the reset time to
  `.agents/state/pause_until` and starts no agent before it. The interrupted run is recorded as `LIMITED`:
  the task keeps its step, spends no QA round and sends no message, and the same role continues from the
  committed work on the first run after the reset. A release waits before its deploy. Delete the file to
  continue earlier, for example after buying more usage. A run that fails while Claude is
  throttled (`api_retry` with `error: rate_limit`) also sets the pause, but stops its task as any failure does.
- **`budget.usage_source: runs`** (recommended, for claude.ai subscriptions): every agent run reports the used
  share of the 5-hour and weekly windows (`rate_limit_event` in the stream), and agent-kit keeps the last
  values in `.agents/state/usage.json`. A value counts until its window resets, and the thresholds below
  are checked before every agent. Usage by your own sessions shows up with the next run. Without data (API key,
  other providers), the mode is `normal`. Claude Code doesn't document the event; it was checked with 2.1.352
  and 2.1.358.
- **`budget.usage_source: none`**: percentages are ignored. Only a reached limit pauses.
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
- **Thresholds** (`runs`, and `statusline` with fresh data):
  - weekly >= `weekly_downgrade_dev_at`: the developer model drops to sonnet
  - weekly >= `weekly_qa_only_at`: `qa_only`
  - weekly >= `weekly_stop_at` or 5-hour >= `five_hour_stop_at`: `stop`
- **Builds and deploys** ignore `qa_only`, because they use little or no quota. They still respect `stop`
  and `paused`.

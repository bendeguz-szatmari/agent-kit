# Configure

## `/configure-project`

The skill runs interactively, once per project. It proposes values and you confirm them. It never
decides on its own.

1. Inspects the codebase (build files, `package.json`, migrations, compose files, CI files) and proposes
   the `stack`, `gate` and `build` sections.
2. Asks about the rest in small groups: stack, database, testing, commands, gate, release build,
   deployment targets (servers, OS, domains, TLS, SSH user, all plain questions, no Ansible), workflow,
   notifications, models and budget.
3. Writes `.agents/profile.yaml` and `.agents/domain.md`, then runs `agentkit-validate`.
4. Deployment bootstrap. If `playbook_dir` is missing or empty, it has you run `! agentctl infra-bootstrap`.
   The infra agent generates the full Ansible set from `.agents/kit/ansible/` on branch `infra/bootstrap`,
   `agentkit-infra-check` runs on it, and an MR is opened for you. After you merge it, the skill walks
   you through `agentctl secrets set <env> <name>` for every secret, then `agentctl provision staging
   --check` and `agentctl provision staging`.
5. Has you try every command: `agentctl gate --local`, `agentctl build --trial`, `agentkit-infra-check`.
6. The git host: `forge: gitlab` or `forge: github`, then token creation, an access check, a check that
   `human_reviewer` exists, and a test commit status on a throwaway branch. On GitLab also the offering,
   tier and `auth_mode` (see [GitLab offering and tier matrix](integrations.md#gitlab-offering-and-tier-matrix));
   on GitHub the agent account and a token without the Workflows permission (see [GitHub](integrations.md#github)).
7. Host settings. GitLab: protected default branch, protected `v*` tags, "Pipelines must succeed". GitHub:
   rulesets for the default branch and `v*` tags with only you on the bypass list, no rebase merging,
   automatic head branch deletion.
8. Discord or Slack (see [Discord setup](integrations.md#discord-setup) and
   [Slack setup](integrations.md#slack-setup)), with one test message per severity.
9. Offers to help write the first backlog tasks. For a larger product, use `/plan-backlog` instead (see
   [below](#from-product-description-to-backlog)).

**Tests that start containers** (Testcontainers, Compose services) work in the gate and in the agents' runs
with the runner's rootless Docker, which `install.sh --system` sets up (see
[Rootless Docker for the runner](install.md#rootless-docker-for-the-runner)). `DOCKER_HOST` comes from the
runner's env file, so the profile commands need no Docker settings. Put extra variables such as
`TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE` in that env file, not in the profile.

The project's `settings.json` denies `agentkit-*` (except the read-only `agentkit-validate`), `ansible*` and
the sensitive `agentctl` commands (`approve-production`, `release`, `provision`, `secrets`,
`infra-bootstrap`) to Claude, so the skill asks you to run those yourself with the `!` prefix. Claude can run
the other `agentctl` commands, and Claude Code asks for your permission every time.

## From product description to backlog

You describe the product once, in as much detail as you like; the kit breaks it into milestones and small
tasks, you approve them, and you get one view of what is done and what to check on staging.

1. **Product description.** Put your long description (often drafted with Claude elsewhere) into
   `.agents/product.md`, replacing the skeleton entirely if you like. It is free-form; nothing validates
   it. `.agents/domain.md` stays the short, authoritative summary. The po and architect agents search
   `product.md` for the sections relevant to their task (they never read it end to end), and the task file
   with its `## Clarifications` wins over it.
2. **`/plan-backlog`** (in `claude`, interactive). It reads `product.md`, `domain.md`, the profile,
   `backlog/MILESTONES.md` and every task. It offers to draft `domain.md` while that is still the skeleton
   (shows the diff, asks), proposes milestones (versions `0.1.0`, `0.2.0`, ... with a goal and 2-5 exit
   criteria each) and writes `backlog/MILESTONES.md` after you confirm. Then, milestone by milestone, it
   proposes small vertical-slice tasks (one MR each, with `depends_on`, `areas`, `priority`, and
   `type: infra` where deployment work is needed) as a table, and writes them after your approval, always
   with `status: idea`. It never changes tasks that are not `idea` and commits nothing. Re-run it for the
   next milestone.
3. **Review** the files, run `agentkit-validate` (or let Claude run it), then commit and push them
   to the default branch.
4. **Approve:** `agentctl promote 0.1.0` (or task IDs) sets the `idea` tasks to `todo`, shows the list,
   asks, and commits and pushes as you. Named tasks that are not `idea` are skipped. You can also ask Claude
   to promote tasks: the permission prompt is then your approval.
5. **Pipeline:** the orchestrator works through the `todo` tasks; you review and merge their MRs.
6. **Report:** `agentctl report [<milestone>]` prints Markdown per milestone: goal and exit criteria,
   counts, a table of tasks (done / in review with the MR / in progress at a step / blocked or needs human
   with the reason / todo / idea / dropped, QA round, gate), the acceptance criteria of done tasks with the
   QA result per criterion, and the release state (staging, production, approval).
7. **Staging checklist:** the report ends with "Check on staging before approving production", a checkbox
   list of every acceptance criterion of every done task, plus deployment changes from `infra-notes.md`
   (new secrets, re-provisioning). The release MR and the `production_approval_needed` message include it.
8. **Approve production** after checking: `agentctl approve-production <version>`.

## Deploy is optional

Remove both the `build:` and the `deploy:` section from `.agents/profile.yaml` (one without the other is
rejected) to let every task end at the merged MR. Then:

- no release MRs, tags, builds or deploys run, and milestones only group tasks in `agentctl report`;
- the architect skips the deployment-impact step, there is no infra agent step, and the gate never adds
  `agentkit-infra-check`;
- `type: infra` tasks are refused while they are `idea` or `todo`;
- `agentctl release`, `approve-production`, `provision`, `secrets`, `build`, `artifacts` and
  `infra-bootstrap` stop with "deploy is off in the profile".

On the server, install with `--no-deploy` (see [System part](install.md#system-part-root-once-per-server)):
no deploy config or deploy state dir for the project, and no deploy user or deploy sudo rule unless another
project deploys. To turn deploy on later, add both sections and run
`sudo ./install.sh --update --project <path> --deploy --remote-url <git-url>`.

## A separate admin repo

`admin_repo:` in the profile moves agent-kit's files (this profile, the backlog, design material and the
specs) into their own repository, so the project's repository only ever gets code. The agents then find
those files under `.agentkit/` next to the code, and the backlog's `status: done` is set by the orchestrator
when an MR is merged. Set it up with `install.sh --admin-repo`: see [Admin repo mode](install.md#admin-repo-mode).
Deploy works as in the in-repo mode; the system part then also needs `--admin-remote-url`.

## Your repository's CLAUDE.md

The agents run Claude Code in a checkout of your repository, so its `CLAUDE.md` files apply to them as
they apply to you: Claude Code loads the root one, and every agent is told to also read the one in each
folder it reads or changes. Nothing needs configuring; agent-kit never passes options that would skip
them (or your `.claude/settings.json`).

When sources disagree, the agents follow this order: the task file, binding design material, `CLAUDE.md`,
the profile's `stack.conventions`, then the patterns of the existing code. The agent-kit rules always win
over `CLAUDE.md`: what a role may write, the spec files as the handoff, never pushing, the final STATUS
line, and everything the guard hook blocks. An agent skips a `CLAUDE.md` instruction that conflicts with
them and says so in its output.

**Merge request guidelines.** When your repository says how a merge or pull request should look (in a
`CLAUDE.md`, `AGENTS.md`, `CONTRIBUTING.md` or a GitHub/GitLab template), the developer agent (the infra agent for
`type: infra` tasks) writes the title and description accordingly to `specs/<id>/merge-request.md`, and the
orchestrator opens the MR with them. This replaces the text that `workflow.mr_description` selects. The
orchestrator still adds a line for each warning that applies (build/test configuration or deployment
changes) and the task ID if the text doesn't name it. GitLab quick actions other than `/label`,
`/milestone` and `/cc` are disabled in it. Without guidelines nothing changes. Branch names, release MRs and
the infra bootstrap MR keep agent-kit's own format.

Keep project conventions in `CLAUDE.md` if you already have them there, and use `stack.conventions` in the
profile for what only the agents need.

## Design material

Mockups, screenshots and design rules go in `design/` at the repository root. You own it: agents read it
but never change it (the guard denies writes, and an agent branch that touches `design/` is not pushed).

```
design/
  README.md       # shared rules: tokens, components, layouts; every UI task reads it
  shared/         # design system, layouts, brand: what many tasks follow
  T-0012/         # samples for one task (HTML/CSS/JS mockup, screenshots)
```

A task lists what applies and says what is binding:

```markdown
---
id: T-0012
...
design: [design/shared/forms.html, design/T-0012/]
---

## Design
Binding: field order and labels in design/T-0012/signup.html; errors below each field.
Illustration only: colours, sample data, the mockup's JavaScript.
```

- `agentkit-validate` and the orchestrator check that every listed path exists on the default branch;
  until it does, the backlog is invalid and the run stops. `agentkit-validate` warns when `design/` grows
  past 20 MB, because every task clone carries it.
- Every agent prompt for the task names the paths and the precedence: the task file wins over `design/`,
  `design/` wins over the repository's `CLAUDE.md` files, and those win over existing code patterns for new
  and changed screens.
- The po copies what is binding into `story.md`, the architect turns it into acceptance criteria that can
  be tested without judging looks, and the developer rebuilds samples with the profile's stack instead of
  copying their code.
- QA saves screenshots of changed screens when the e2e tool drives a browser. The MR's "Design check"
  section links them next to the design material, so you compare the looks when you review.
- Exclude `design/` from your linter, formatter and test discovery when it holds code, and keep real
  customer data and secrets out of it.

`backlog/MILESTONES.md` format (checked by `agentkit-validate`: one heading per version, and every task's
`milestone` must be listed):

```markdown
# Milestones

## 0.1.0: Walking skeleton that can be deployed
Exit criteria:
- A visitor can open the home page on staging
- The health check is green on staging

Optional free text.
```

Milestones are three-part versions because the milestone becomes the release version (tag `v0.1.0`), and
deployments compare versions.

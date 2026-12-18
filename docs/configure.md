# Configure

## `/configure-project`

The skill runs interactively, once per project. It proposes values and you confirm them. It never
decides on its own.

1. Inspects the codebase (build files, `package.json`, migrations, compose files, CI files) and proposes
   the `stack`, `gate` and `build` sections.
2. Asks about the rest in small groups: stack, database, testing, commands, gate, release build,
   deployment targets (servers, OS, domains, TLS, SSH user, all plain questions, no Ansible), workflow,
   notifications, models and budget.
3. Writes `.agents/profile.yaml` and `.agents/domain.md`, then has you run `! agentkit-validate`.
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
8. Discord (see [Discord setup](integrations.md#discord-setup)), with one test message per severity.
9. Offers to help write the first backlog tasks. For a larger product, use `/plan-backlog` instead (see
   [below](#from-product-description-to-backlog)).

The project's `settings.json` denies `agentctl`, `agentkit-*`, `git push` and `ansible*` to Claude, so
the skill asks you to run those commands yourself with the `!` prefix.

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
3. **Review** the files, run `! agentkit-validate`, then commit and push them to the default branch.
4. **Approve:** `agentctl promote 0.1.0` (or task IDs) sets the `idea` tasks to `todo`, shows the list,
   asks, and commits and pushes as you. Named tasks that are not `idea` are skipped.
5. **Pipeline:** the orchestrator works through the `todo` tasks; you review and merge their MRs.
6. **Report:** `agentctl report [<milestone>]` prints Markdown per milestone: goal and exit criteria,
   counts, a table of tasks (done / in review with the MR / in progress at a step / blocked or needs human
   with the reason / todo / idea / dropped, QA round, gate), the acceptance criteria of done tasks with the
   QA result per criterion, and the release state (staging, production, approval).
7. **Staging checklist:** the report ends with "Check on staging before approving production", a checkbox
   list of every acceptance criterion of every done task, plus deployment changes from `infra-notes.md`
   (new secrets, re-provisioning). The release MR and the `production_approval_needed` message include it.
8. **Approve production** after checking: `agentctl approve-production <version>`.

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

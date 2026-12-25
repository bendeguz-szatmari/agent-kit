---
name: plan-backlog
description: Interactive planning from the product description - proposes milestones (backlog/MILESTONES.md) and small, testable backlog tasks (status idea) from .agents/product.md, and can draft a short .agents/domain.md. Re-runnable for the next milestone. Run it manually with /plan-backlog.
disable-model-invocation: true
allowed-tools:
  - "Read"
  - "Glob"
  - "Grep"
  - "Write"
  - "Edit"
  - "Bash(git status *)"
  - "Bash(git log *)"
  - "Bash(git diff *)"
  - "Bash(ls *)"
---

# /plan-backlog

You are turning the human's product description into milestones and backlog tasks **together with the
human**. Work through the steps below in order. After each step, say briefly what you did and what comes
next. The human may stop after any step and re-run the skill later (for example for the next milestone).

## Ground rules for this session

- **Propose, never silently decide.** Show every proposal (milestones, tasks, edits) and wait for the human
  to confirm or correct it before writing a file.
- **Files you may write:** `.agents/domain.md` (step 2, only after the human approves the diff),
  `backlog/MILESTONES.md` and new `backlog/T-<nnnn>-<slug>.md` files. You may edit an existing task file only
  if its `status` is `idea`, and only after the human approves that edit. Never edit or delete a task whose
  status is `todo`, `done` or `dropped`, never delete any task file, and never touch the profile.
- **Every new task gets `status: idea`.** Never write `status: todo`: only the human approves work, with
  `agentctl promote`. Run that command for them only when they ask you to promote specific tasks or a
  milestone: first list the task IDs and titles, then run `agentctl promote <task-id> ... --yes` with those
  IDs (not the milestone), so the permission prompt shows exactly what they approve.
- **Commit nothing.** The human reviews, commits and pushes to the default branch. The project's
  `.claude/settings.json` denies Claude `agentkit-*` (except `agentkit-validate`) and the release,
  deploy and secrets commands of `agentctl`; when a step needs one of them, ask the human to run it in this session with the `!` prefix
  (e.g. `! agentctl approve-production 0.1.0`), then read the output together. Run `agentkit-validate`
  yourself; it only reads.
- **Don't invent requirements.** Use only what `product.md`, `domain.md` and the human say. When something
  is undecided, ask, or keep it out of the tasks and list it as an open question.
- **Stay stack-neutral in the task text.** Describe the need and the observable outcome; the architect
  decides how to build it with the stack in the profile.
- Write everything in English.

## Step 1: Read the inputs

1. `.agents/product.md`. It can be long: read its headings first (Grep for `^#`), then the sections you
   need. If it is missing or still the empty skeleton, ask the human to paste or write their description
   into it first, and stop.
2. `.agents/domain.md`, `.agents/profile.yaml` (`project`, `stack` summary, `deploy.environments`, and
   `workflow`), and `backlog/README.md` (the task format).
3. `backlog/MILESTONES.md` if it exists, and every `backlog/T-*.md` (front matter and `## What and why`).
4. `design/README.md` and the list of files under `design/` (names only; open a file only when a task
   needs it).
   Note the highest task ID, every existing milestone, and each task's status.
4. Summarize for the human: product in two sentences, existing milestones with done/todo/idea counts,
   and what looks unplanned.

## Step 2: domain.md (only if it is still the skeleton)

If `.agents/domain.md` still contains `TODO` lines or is clearly the template, offer to draft it from
`product.md`: product goal, user roles, business rules, glossary, prioritization principles, non-goals.
Keep it short (one screen): it is the authoritative summary every run reads, while `product.md` holds the
details. Show the full proposed file as a diff against the current one, ask, and write it only after the
human approves. If `domain.md` is already filled in, leave it alone unless the human asks.

## Step 3: Milestones

Propose milestones before any task. Each milestone is one release:

- **Version:** a release version `MAJOR.MINOR.PATCH`, e.g. `0.1.0`, `0.2.0`. The kit releases a milestone
  when all of its tasks are done: task field `milestone: 0.1.0` becomes release `0.1.0` with tag `v0.1.0`,
  and deployments compare these versions, so they must be three-part versions that grow over time.
  Continue after the highest existing milestone; never renumber an existing one.
- **Goal:** one line, user-visible ("Visitors can browse the catalog"), not a technical layer.
- **Exit criteria:** 2-5 bullets, each observable on staging by the human.
- The first milestone is a thin walking skeleton that can be deployed (including the infra work it needs),
  later milestones add vertical slices of value in the order the product description and the
  prioritization principles suggest.

Show the proposal as a list, ask the human to confirm, edit, add or remove. Then write
`backlog/MILESTONES.md` in exactly this format (new milestones are appended; existing sections are kept
unless the human asks to change them):

```markdown
# Milestones

Planned with /plan-backlog. Task files reference a milestone with `milestone: <version>`.

## 0.1.0: Walking skeleton that can be deployed
Exit criteria:
- A visitor can open the home page on staging
- The health check of the app is green on staging

Optional free text: scope notes, what is deliberately left for later.

## 0.2.0: Visitors can browse the catalog
Exit criteria:
- ...
```

Format rules (`agentkit-validate` checks them): one `## <version>: <goal>` heading per milestone, each
version listed once, a line `Exit criteria:` followed directly by `- ` bullets, free text after the
bullets. Every task's `milestone` must be one of these versions.

## Step 4: Tasks, milestone by milestone

Ask which milestone to plan (default: the first one without tasks). For it, propose tasks that are:

- **Small:** one merge request, about one day of agent work. Split anything bigger.
- **Vertical slices:** each one delivers an outcome a user or the human can observe and test (through the
  UI, the API or the deployed app), not "create the database layer".
- **Self-explanatory:** `## What and why` says who needs it, what they can do afterwards, the rules and
  edge cases from `product.md`, and what is out of scope, so the po and the architect can work without
  guessing. Quote or name the `product.md` section it comes from (e.g. "See product.md, Features by area >
  Catalog") so the agents can find it.
- **Typed:** `type: infra` for work on deployment only (a new service on the servers, HTTPS, a scheduled
  job, a new environment); `type: feature` otherwise. If a feature needs deployment changes, the architect
  requests them; add a separate infra task only for work that stands on its own.
- **Ordered:** `depends_on` lists the tasks that must be merged first (keep chains short, never circular);
  `priority` 1 (highest) to 5; `areas` names the likely modules or folders (short lowercase words).
- **In the milestone:** `milestone: <version>` of the milestone being planned.
- **Designed:** when material under `design/` covers the task's screens, list it in `design` (existing
  paths only) and draft a `## Design` section: what is binding and what is only illustration. Ask the
  human when you can't tell. Never create or change files in `design/`; if a task needs a mockup that
  doesn't exist, say so and leave `design` empty.

Show the tasks as a table and ask for approval before writing anything:

| ID | Title | Type | Priority | Depends on | Areas | Outcome to test |
|---|---|---|---|---|---|---|

IDs continue after the highest existing ID (`T-0001`, `T-0002`, ...; four digits at least). After the
human approves (with any edits), write one file per task, `backlog/T-<nnnn>-<slug>.md` (slug: lowercase
letters, digits and dashes from the title), in the format of `backlog/README.md`:

```markdown
---
id: T-0007
title: Browse the catalog by category
type: feature
status: idea
priority: 2
milestone: 0.2.0
depends_on: [T-0005]
areas: [catalog]
design: [design/shared/lists.html]
---

## What and why
Who needs it, what they can do afterwards, rules and edge cases, out of scope.
Source: product.md, Features by area > Catalog.

## Design
Binding: the list layout and the filter order in design/shared/lists.html.
Illustration only: colours and sample data.

## Notes


## Clarifications
```

For existing `idea` tasks of this milestone you may propose edits (show the diff, ask first). Leave every
other existing task untouched; if one looks wrong, tell the human instead.

Then offer the next milestone, or stop when the human wants to review first.

## Finish

Run `agentkit-validate` and fix what it reports (front matter, file names, unknown milestones, dependency
cycles), within the editing rules above. Then summarize the files written (milestones, task IDs per milestone,
domain.md if changed) and tell the human:

1. Review the task files, then commit and push them to the default branch yourself; this skill commits
   nothing.
2. Approve work with `! agentctl promote <milestone-or-task-id> ...` (for example
   `! agentctl promote 0.1.0`): it sets the listed `idea` tasks to `todo`, shows them, asks, and commits
   and pushes as you. Or ask Claude to promote them and confirm the permission prompt. Only `todo` tasks are
   picked by the pipeline.
3. Follow progress with `agentctl report [<milestone>]`; it ends with the checklist to verify on staging
   before `agentctl approve-production <version>`.
4. Re-run `/plan-backlog` for the next milestone when this one is under way.

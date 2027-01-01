# Backlog

This folder is the product backlog: **one Markdown file per task**. You (the human) own it. You write,
prioritize and approve tasks here, on the default branch, directly or through your own merge requests.
The agents change a task file **only inside their own feature merge request** (to mark it `done`), never
on the default branch.

The detailed pipeline state (planning, designing, QA round, ...) is not stored here. It lives in the
local SQLite database; see it with `agentctl status`.

## File name

`backlog/T-0012-short-slug.md`: the task ID, then a lowercase slug of letters, digits and dashes.
The ID in the file name must match the `id` in the front matter. Create new tasks with:

```
agentctl new "Export inspection report as PDF"
```

It picks the next free ID, copies `task.md`, sets `status: idea` and opens the file in `$EDITOR`.
To plan many tasks from `.agents/product.md`, run `/plan-backlog` in `claude` instead. Approve `idea` tasks
with `agentctl promote <task-id|milestone> ...` (sets `todo`, commits and pushes as you).
(`task.md` in this folder is the template; it is not a task.)

## Format

```markdown
---
id: T-0012
title: Export inspection report as PDF
type: feature           # feature | infra (default: feature)
status: todo            # idea | todo | done | dropped
priority: 2             # 1 = highest
milestone: 0.3.0        # optional; groups tasks into a release (version x.y.z)
depends_on: [T-0009]    # task IDs that must be done (merged) first
areas: [reports, export] # optional hint: modules/folders it will likely touch
design: [design/T-0012/] # optional: design material under design/ (must exist)
---

## What and why
Free text: the need, who it's for, any constraints.

## Design
Binding: the field order and labels in design/T-0012/report.html, the PDF's header layout.
Illustration only: colours, the sample data, the mockup's JavaScript.

## Notes
Optional links, examples, screenshots.

## Clarifications
Answers to the agents' open questions go here (add them when a task is blocked).
```

Put mockups, screenshots and other design material in `design/` (see `design/README.md`), not in this
folder: `design/T-0012/` for one task, `design/shared/` for what many tasks follow. The agents read it but
never change it.

## Milestones (`MILESTONES.md`, optional)

`/plan-backlog` writes `backlog/MILESTONES.md` (you may also write it by hand). It is not a task file.

```markdown
# Milestones

## 0.1.0: Walking skeleton that can be deployed
Exit criteria:
- A visitor can open the home page on staging
- The health check is green on staging

Optional free text.
```

One `## <version>: <goal>` heading per milestone, a line `Exit criteria:` followed by `- ` bullets, then
optional free text. `agentctl report` shows the goal and exit criteria next to the progress, and
`agentctl promote <milestone>` approves all `idea` tasks of a milestone at once.

## Statuses (human-level only)

| Status | Meaning |
|---|---|
| `idea` | Not approved for work. The PO never picks it. New tasks start here. |
| `todo` | Approved. The PO may pick it once its dependencies are done. |
| `done` | Merged. Set by the agent's feature merge request itself, so merging completes the task atomically. If the merge request is closed unmerged, the task stays `todo`. |
| `dropped` | Abandoned. If the task is in the pipeline, the orchestrator stops, closes its merge request and removes its worktree. Setting it back to `idea` has the same effect. |

## Rules

- `depends_on` is satisfied when every listed task is `status: done` on the default branch.
- Among eligible `todo` tasks the PO follows `priority` (then ID), the prioritization principles in
  `.agents/domain.md`, and avoids tasks likely to touch the same `areas` as open agent merge requests.
- `type: infra` tasks (e.g. "add Redis", "move a test environment to a new host", "enable HTTPS") are
  handled by the infra agent instead of the developer. Their merge request title starts with `[infra]`.
- `milestone`: when every task with the same milestone is `done`, the release manager prepares a release.
- `milestone` is a release version `MAJOR.MINOR.PATCH` (e.g. `0.3.0`; a leading `v` is ignored): the
  release is `0.3.0` and its tag `v0.3.0`.
- Validation (`agentkit-validate`, also run before every pipeline run) checks: unique IDs, ID matches the
  file name, known status and type, existing `depends_on` IDs, no dependency cycles, and (when
  `MILESTONES.md` exists) that every task's milestone is listed there once. The pipeline does not
  start while a backlog file is invalid.

## When a task is blocked

You get a Discord or Slack message (and a merge request comment if one exists) naming the questions, usually in
`specs/<id>/open-questions.md`. The message links to that file on the task's branch; with an open merge request, the
comment contains the questions. Answer them under `## Clarifications` in the task file and commit to the
default branch. The task resumes automatically on the next run (or run `agentctl resume <id>`).
If another task must be merged first, add it to `depends_on` in the same file: the task waits until that one is
done, then resumes by itself.

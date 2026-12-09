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
(`task.md` in this folder is the template; it is not a task.)

## Format

```markdown
---
id: T-0012
title: Export inspection report as PDF
type: feature           # feature | infra (default: feature)
status: todo            # idea | todo | done | dropped
priority: 2             # 1 = highest
milestone: v0.3         # optional; groups tasks into a release
depends_on: [T-0009]    # task IDs that must be done (merged) first
areas: [reports, export] # optional hint: modules/folders it will likely touch
---

## What and why
Free text: the need, who it's for, any constraints.

## Notes
Optional links, examples, screenshots.

## Clarifications
Answers to the agents' open questions go here (add them when a task is blocked).
```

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
- Validation (`agentkit-validate`, also run before every pipeline run) checks: unique IDs, ID matches the
  file name, known status and type, existing `depends_on` IDs, no dependency cycles. The pipeline does not
  start while a backlog file is invalid.

## When a task is blocked

You get a Discord message (and a merge request comment if one exists) naming the questions, usually in
`specs/<id>/open-questions.md`. Answer them under `## Clarifications` in the task file and commit to the
default branch. The task resumes automatically on the next run (or run `agentctl resume <id>`).

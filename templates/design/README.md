# Design

This folder holds the design material the agents build against. You (the human) own it: agents read it but
never change it, and an agent branch that touches `design/` is not pushed. Nothing here is required; delete
the parts you don't use.

How it is used:

- **This file** holds the shared rules. Every agent that works on a task reads it before designing or
  building any UI, even when the task lists no design material.
- **`shared/`** holds material many tasks follow: a design system (colours, spacing, typography), common
  page layouts, components, brand assets.
- **`T-0012/`** (one folder per task, named after its ID) holds samples for one task: an HTML/CSS/JS mockup,
  screenshots, a sketch.
- A task names what applies in its front matter, `design: [design/shared/forms.html, design/T-0012/]`, and
  says in its `## Design` section what is binding and what is only illustration. `agentkit-validate`
  checks that the listed paths exist.

Precedence: the task file (with its `## Clarifications`) wins over this folder, and this folder wins over
existing code patterns for new and changed screens. Existing screens change only when a task asks for it.

The agents rebuild samples with the project's own stack; they never copy a sample's code, scripts or
dependencies unless the task says so. QA saves screenshots of changed screens and the merge request links
them next to the design material, so you can compare the result. QA does not judge looks.

Keep it small and free of secrets: every task clone carries this folder (`agentkit-validate` warns above
20 MB), and it is part of your repository. Use placeholder data, never real customer data. If the samples
contain code, exclude `design/` from your linter, formatter and test discovery.

## Rules

TODO, or delete this section. For example:
- Colours, spacing and fonts: only the tokens in `shared/tokens.css`.
- Forms: one column, labels above fields, errors below the field.
- Buttons: one primary action per screen, on the right.

## Contents

| Path | What it is | Binding? |
|---|---|---|
| `shared/` | | |

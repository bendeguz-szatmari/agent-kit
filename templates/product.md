# Product description

This is the long, free-form description of the product. You may replace this whole file with your own
document (for example one drafted elsewhere); the headings below are only a suggestion. Nothing validates
this file, and an empty skeleton is fine.

How it is used:

- `/plan-backlog` (run it in `claude`) reads it to propose milestones and tasks, and can draft the short
  `.agents/domain.md` from it.
- The po and architect agents search it for the sections relevant to the task at hand. `.agents/domain.md`
  stays the short, authoritative summary, and a task file (with its `## Clarifications`) always wins over
  this document.

Tips: use clear headings and the same words as the glossary in `domain.md`, so the agents find the right
section by searching. Mark anything undecided under "Open questions" instead of guessing.

## Vision

What the product is, for whom, and why it should exist. What success looks like.

## Users

One subsection per user role: who they are, what they want to achieve, what they may and may not do.

## Features by area

One subsection per functional area (for example "Accounts", "Catalog", "Reports"). For each feature:
what the user can do, the rules that apply, and examples. Note what belongs in a first version and what
can wait.

### <Area>

- <Feature>: <behavior, rules, examples>

## Non-functional requirements

Performance, availability, security and privacy, accessibility, supported devices and browsers,
languages, data retention, audit needs.

## Constraints

Fixed decisions and limits: budget, deadlines, required integrations, hosting or legal constraints,
things that must stay compatible.

## Open questions

Things not decided yet. `/plan-backlog` keeps tasks that depend on them as ideas or asks you first.

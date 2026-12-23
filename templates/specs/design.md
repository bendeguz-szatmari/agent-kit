# Design: <task ID> <title>

## Summary
The approach in a few sentences.

## Affected modules and files
| Path | New/changed | Purpose |
|---|---|---|

## Design material
Which parts of `design/` (the task's material and the shared rules in `design/README.md`) this change
follows: components, tokens, layouts. Any deviation, with the reason. "None" if no UI is involved.

## Data model and migrations
Entities, fields, constraints, indexes; the migration(s) to add with the profile's migration tool. "None" if not applicable.

## API and interfaces
Endpoints, messages, UI screens or components: inputs, outputs, errors. "None" if not applicable.

## Risks and edge cases
Security, backward compatibility, performance, concurrency, data integrity.

## Implementation steps
1. Small, ordered steps; each names its unit tests.

## Test strategy
| Criterion | Unit tests | End-to-end tests | QA checks it with |
|---|---|---|---|
| AC-1 | | | `stack.commands.<name>` |

## Deployment impact
"None", or a pointer to infra-request.md.

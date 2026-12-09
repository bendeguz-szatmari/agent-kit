# Infra notes: <task ID or infra-bootstrap>

Written by the infra agent. This text goes into the merge request under "Deployment changes, action needed".

## What changed
Files, roles and playbooks changed under the playbook directory, and why.

## Secrets you must set
| Environment | Name | Description | Command |
|---|---|---|---|
| | | | `agentctl secrets set <env> <name>` |

(Names only, never values. "None" if no new secrets.)

## Provisioning
Must provisioning be re-run? yes/no, per environment, with the exact command (`agentctl provision <env> --check`, then `agentctl provision <env>`).

## Infra check
Result of `agentkit-infra-check` (passed / skipped steps and why).

## Risks and rollback
What could go wrong on the first real run and how to undo it.

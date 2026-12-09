# Deploy report: <version> to <environment>

## Summary
Result (success / failed and rolled back / blocked / failed, manual action needed), start and end time.

## Artifact
Version, tag, commit SHA, manifest checksum, files with their SHA-256.

## Check mode (diff summary)
Hosts touched, tasks that would change, files and services affected. Unexpected changes: none / list.

## Run result
Result of `agentkit-deploy run`, changed/failed task counts, short output excerpt if it failed.

## Smoke check
Result of `agentkit-deploy smoke` (and of the second smoke check after a rollback, if any).

## Rollback
Not needed / succeeded (to version ...) / failed.

## Next action for the human
What to do now, with exact commands where possible.

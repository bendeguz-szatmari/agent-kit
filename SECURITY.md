# Security policy

agent-kit runs LLM coding agents unattended and deploys with Ansible, so security reports are very welcome.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private vulnerability reporting instead:
**Security → Report a vulnerability** on this repository. Include the version (commit), your host OS,
the affected component (orchestrator, `agentkit-runner-exec`, `agentkit-deploy`, guard hook, installer)
and, if possible, a minimal reproduction.

You can expect an acknowledgement within a week. Fixes are released on `main`; there are no maintained
older release branches.

## Threat model in short

The full model is in [docs/security.md](docs/security.md). The boundaries we consider in scope:

- **Agents and all repo code** (gate steps, builds, infra checks) run as `agentkit-runner`, which must not
  obtain the orchestrator's GitLab token or Discord or Slack webhooks, nor execute code as the orchestrator.
- **Results** return only as git bundles; nothing from the runner's repository or git config may execute as
  the orchestrator.
- **`agentkit-deploy`** (the only path to Ansible against real hosts, run as the `deploy` user) must deploy
  only reviewed, tagged playbooks and the built artifact, must refuse production without a human approval
  commit, and must not reveal vault values or SSH keys to its caller.
- **The guard hook and the settings deny rules** limit agents per role, but are defence in depth, not a
  sandbox. Bypasses are still worth reporting.

Known, documented residual risks (artifact provenance, runner-reported gate results, the runner holding the
Claude credential) are listed in [docs/security.md](docs/security.md) and are not vulnerabilities by
themselves, but ideas to reduce them are welcome as regular issues.

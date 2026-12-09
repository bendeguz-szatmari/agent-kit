# Deployment (Ansible)

This directory holds everything needed to set up the servers and to deploy the
application. It started from the agent-kit reference set; the **infra agent
adapts it** to this project (stack, artifacts, hosts) through merge requests that
a human reviews. Nobody needs to edit these files by hand.

## The three playbooks

| Playbook | Who runs it | What it does |
|---|---|---|
| `provision.yml` | Only a human, via `agentctl provision <env>` | Sets up the servers: base packages, the app user, firewall, security updates and time sync on every host (`common`); PostgreSQL on `db` hosts; the runtime for the app type on `app` hosts; nginx on `web` hosts. It does not deploy the app. Safe to run again. |
| `deploy.yml` | The deployer, via `agentkit-deploy run` | Copies the built artifact to `/opt/<app>/releases/<version>/` on each `app` host, points the `current` symlink at it, restarts the service, waits until the health check passes, then deletes old releases (keeps the newest `app_keep_releases`, default 5, and never the active one). Hosts are updated one at a time; the first failure stops the run. |
| `rollback.yml` | The deployer, via `agentkit-deploy rollback` | Points `current` back at an earlier release that is still on the host and restarts the service. No artifact is copied. It uses `app_version` if that release is on the host, otherwise the release just before the active one. |

On the hosts:

```
/opt/<app>/releases/1.4.0/
/opt/<app>/releases/1.5.0/
/opt/<app>/current -> /opt/<app>/releases/1.5.0
/etc/<app>/<app>.env          environment for the service (has secrets, mode 0640)
/etc/systemd/system/<app>.service
```

## How variables flow

1. **`agentkit-deploy`** passes exactly two extra vars: `app_version` and
   `artifact_dir` (absolute path of that version's artifacts on the deploy
   machine). The artifact copied is `{{ artifact_dir }}/{{ app_artifact_name }}`.
2. **`group_vars/all/main.yml`**: settings shared by all environments, such as
   `app_name`, `app_type` (`java_service`, `node_service` or `static_site`; it
   picks the role used by the playbooks), `app_artifact_name`, `app_port`,
   `app_health_path`, the database names, and the service environment
   (`app_env` for plain values, `app_secret_env` for values from the vault).
3. **`group_vars/<env>/main.yml`**: per-environment settings (domain, TLS).
4. **`group_vars/<env>/vault.yml`**: secrets, encrypted with ansible-vault. Each
   is named `vault_*` and declared in `secrets.schema.yml`. Values are set with
   `agentctl secrets set <env> <name>`; `vault.yml.example` shows the layout.
5. **Role defaults** (`roles/*/defaults/main.yml`): everything else, with a
   comment on each setting. Override them in group_vars.

The inventories (`inventories/<env>.yml`) put every host under a group named
after the environment, so `group_vars/<env>/` applies, and into the groups
`app`, `db` and `web` (one host may be in several).

## Roles

- `common`: base packages, app user and group, ufw firewall (SSH plus the ports
  roles open), unattended security updates, time zone and chrony.
- `java_service`: JRE, systemd unit running `current/<jar>`, env file.
- `node_service`: Node.js (NodeSource or distro), systemd unit running
  `current/<entrypoint>`, env file, optional `npm ci --omit=dev`.
- `static_site`: SPA build under releases + `current`; nginx serves it.
- `nginx_site`: reverse proxy (or static vhost), gzip, security headers,
  optional Let's Encrypt via certbot (webroot).
- `postgresql`: server, app database and user (password from the vault),
  local-only access by default, nightly `pg_dump` with retention.
- `app_release`: shared tasks for the releases layout (copy, prune, pick the
  rollback target, health check). Used by the three app roles.

## Rules the code follows

These are checked by `agentkit-infra-check`:

- Tasks that handle secrets use `no_log: true`.
- Packages use `state: present`, never `latest`.
- No `ignore_errors`, no piping downloads into a shell.
- Nothing runs on the deploy machine itself (no `delegate_to: localhost`,
  `local_action`, `connection: local` or `hosts: localhost`), except the
  test playbooks in `test/`, which agent-kit's own tests use.
- Collection versions are pinned in `requirements.yml`.

`.ansible-lint` sets the production profile. `ansible-lint` and
`ansible-playbook --syntax-check` run without the real vault.

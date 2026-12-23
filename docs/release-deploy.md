# Release, build and deploy

1. All tasks of a `milestone` are `done` on the default branch. The release-manager writes
   `CHANGELOG.md`, the version bump and release notes on `release/<version>`. The gate runs, and the
   **orchestrator** opens the release MR. The release-manager has no `glab`, no `gh` and no push.
2. You merge it. The step becomes `awaiting_tag` and you get a notification.
3. You run `agentctl release tag <version>` with **your own** git credentials. It shows the merge commit,
   creates the annotated tag `v<version>`, pushes it, and creates the release on GitLab or GitHub with the notes.
4. **Build:** the gate runs on the tag first. A red gate is `build_failed`. Then `build.command` runs (via
   `bash -c`, with `{version}` substituted and `build.env` set) as the runner user in a fresh checkout of the
tag. The runner copies the artifacts (regular files and directories only, never through a symlink or out
of the checkout) into its outbox; the orchestrator copies them again without following symlinks. Each
   `build.artifacts` glob must match. A single matching file is stored as a file, several matches as a
   directory. The result is `.agents/artifacts/<version>/<name>` plus `manifest.json` (tag, SHA,
   toolchain versions, a SHA-256 per file). The directory is made read-only, and the manifest checksum
   goes into `releases`. Old artifacts beyond `build.keep_last` are pruned, except deployed ones and
   rollback targets.
5. **Pre-deploy check:** every secret in the tag's `secrets.schema.yml` must be listed in
   `group_vars/<env>/vault.index`, and the tag's provisioning files must match the version last
   provisioned on that environment. Otherwise the release stays at `built` and you get a `needs_human`
   message with the exact `agentctl secrets set ...` / `agentctl provision ...` commands.
6. **Staging:** the deployer agent runs `agentkit-deploy check`, then `run`, then `smoke`. On failure it
   runs `rollback` and `smoke`. On success you get `production_approval_needed`.
7. You run `agentctl approve-production <version>`. It shows what is on staging, asks for confirmation,
   then commits `releases/approvals/<version>-production` as you and pushes it.
8. **Production:** the same artifact, with the same manifest checksum, is deployed. It is never
   rebuilt. The deploy report is attached to the release on GitLab or GitHub and sent to Discord or Slack.

**`agentkit-deploy` guarantees:**

- Under sudo, the project root, remote URL and state dir come only from
  `/etc/agentkit/deploy.d/<project>.yaml`. The caller gives the project's name (`agentkit-deploy run <project>
  <env> <version>`); without that file the project can't be deployed.
- Every git read goes to the deploy-owned **mirror** (`<state_dir>/mirror.git`, cloned and fetched from
  `remote_url` by `agentkit-deploy` itself, with system/global git config disabled). The profile,
  playbooks and inventories come from the **release tag** in the mirror (`git archive` into a temp
  directory); vault files and approvals come from the default branch in the mirror. The project's
  `.git` (local tags, branches, config) is never used.
- The `ansible-playbook` argv is built inside the tool, with only `--extra-vars app_version=...` and
  `artifact_dir=...`. Ansible, `ansible-galaxy` and smoke checks run in a temp directory with an
  environment built from scratch (`PATH`, `HOME`, `LANG` and the `ANSIBLE_*` variables the tool sets);
  `ANSIBLE_CONFIG` is always the tag's `ansible.cfg` (or `/dev/null`).
- The first deploy of a version, which must go to an `approval: auto` environment, copies
  `.agents/artifacts/<version>/` into `<state_dir>/artifacts/<version>/` without following symlinks
  (symlinks and special files are refused), verifies the **copy** against the build's manifest checksum
  and deploys the copy. Every later deploy of that version (production, rollbacks) uses that copy as-is,
  re-verified, never re-copied: production gets exactly the bytes staging got.
- `run` for production re-checks the approval file and its commit authors (no agent identity, and every
  commit that touched it on the default branch's **first-parent** chain), requires a successful deploy
  of the version to an `approval: auto` environment, and refuses when no staged copy exists.
- `run` on an `approval: human` environment refuses a version **older** than the one currently deployed
  there successfully (semantic-version order), so an old approval cannot be replayed to downgrade
  production. `rollback` is the only way back.
- `rollback` redeploys the previous successful version with that version's own `rollback.yml`.
- `check`, `run` and `rollback` take an exclusive lock (`<state_dir>/deploy.lock`) and fail fast when
  another one is running. `run`/`rollback` write a `started` record before Ansible and the final record
  after; a `started` without a result shows as **interrupted** in `agentctl status` and `agentctl artifacts`.
- The caller (the deployer agent, as the runner user) never sees raw Ansible output: `check` (check mode,
  **no** `--diff`), `run` and `rollback` print only `TASK <name> on <host>: changed|failed` lines, the
  `PLAY RECAP` and the exit code. The full output (secrets masked) is logged to `<state_dir>/logs/`
  (`0700`, files `0600`, deploy user only).
- `provision` (run only by you through `agentctl provision`) accepts only refs on the default branch, and
  is the only subcommand that prints full Ansible output and runs check mode with `--diff`.

## Profile examples (`build` and `stack.commands`)

**Spring Boot, Gradle `bootJar`**

```yaml
stack:
  build_tool: gradle
  commands:
    install: ./gradlew --no-daemon dependencies
    build: ./gradlew --no-daemon assemble
    lint: ./gradlew --no-daemon spotlessCheck
    test_unit: ./gradlew --no-daemon test
    test_e2e: ./gradlew --no-daemon integrationTest
    dev_server: ./gradlew bootRun
build:
  command: ./gradlew --no-daemon clean bootJar -Pversion={version}
  artifacts:
    - path: build/libs/*.jar      # disable the plain jar (tasks.jar { enabled = false }) so one file matches
      name: app.jar
```

**Maven multi-module** (CI-friendly versions with `${revision}`)

```yaml
stack:
  build_tool: maven
  commands:
    install: ./mvnw -B -ntp dependency:go-offline
    build: ./mvnw -B -ntp -DskipTests package
    lint: ./mvnw -B -ntp -DskipTests verify -Pcheckstyle
    test_unit: ./mvnw -B -ntp test
    test_e2e: ./mvnw -B -ntp verify -Pe2e
    dev_server: ./mvnw -pl app spring-boot:run
build:
  command: ./mvnw -B -ntp clean package -DskipTests -Drevision={version}
  artifacts:
    - path: app/target/app-*.jar
      name: app.jar
    - path: worker/target/worker-*.jar
      name: worker.jar
```

**Vite / React SPA (`dist/`)**

```yaml
stack:
  build_tool: npm
  commands:
    install: npm ci
    build: npm run build
    lint: npm run lint
    test_unit: npx vitest run
    test_e2e: npx playwright test
    dev_server: npm run dev
build:
  command: npm ci && VITE_APP_VERSION={version} npm run build
  env: {}                          # don't set NODE_ENV=production here: npm ci would skip devDependencies (vite)
  artifacts:
    - path: dist/
      name: web
```

**Next.js server build** (`output: 'standalone'` in `next.config.js`)

```yaml
build:
  command: npm ci && npm run build
  env: {NEXT_TELEMETRY_DISABLED: "1"}
  artifacts:
    - path: .next/standalone/
      name: server
    - path: .next/static/
      name: static
    - path: public/
      name: public
```

Without `standalone`, collect `.next/`, `package.json` and the lockfile, and let the infra agent's role
run `npm ci --omit=dev` on the host.

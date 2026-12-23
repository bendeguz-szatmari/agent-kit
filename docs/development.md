# Development

```bash
uv sync
uv run ruff check && uv run ruff format --check && uv run mypy && uv run pytest
~/.local/bin/shellcheck -x install.sh scripts/deps.sh
```

`tests/docker` runs `install.sh --system --yes` in fresh Ubuntu 24.04, Debian 12, Rocky Linux 9 and Fedora 41
containers (network needed, roughly 15 s to 2 min each) and checks that a second run installs nothing. On
Ubuntu it also drives the interactive install and upgrade (`scripts/wizard.sh`) through a pseudo-terminal. It
is skipped without a working Docker or with `AGENTKIT_SKIP_DOCKER=1`; `-k ubuntu` selects one distribution.

## Bumping pinned tool versions

`install.sh --system` installs pinned versions defined as constants at the top of `scripts/deps.sh`:
`UV_VERSION` with one `UV_SHA256` entry per target, `ANSIBLE_CORE_VERSION`, `ANSIBLE_LINT_VERSION`. To bump
uv, change `UV_VERSION` and replace every checksum with the value from the release's
`uv-<target>.tar.gz.sha256` files; to bump ansible, change the version constants (ansible-lint's own
`ansible-core` requirement must still be met). Re-running `--system` does not upgrade tools that are already
present; remove `<prefix>-tools` or `<bin-dir>/uv` first to pick up a new pin.

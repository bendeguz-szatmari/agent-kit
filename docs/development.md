# Development

```bash
uv sync
uv run ruff check && uv run ruff format --check && uv run mypy && uv run pytest
~/.local/bin/shellcheck -x install.sh scripts/deps.sh
```

`tests/docker` runs `install.sh --system --yes` in fresh Ubuntu 24.04, Debian 12, Rocky Linux 9 and Fedora 41
containers (network needed, roughly 15 s to 2 min each) and checks that a second run installs nothing. It
is skipped without a working Docker or with `AGENTKIT_SKIP_DOCKER=1`; `-k ubuntu` selects one distribution.

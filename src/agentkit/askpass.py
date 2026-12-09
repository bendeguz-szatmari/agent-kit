"""`agentkit-askpass`: GIT_ASKPASS helper. Prints the GitLab token for HTTPS pushes without putting it
on a command line or on disk. Username prompts get `oauth2` (accepted by GitLab for tokens)."""

from __future__ import annotations

import os
import sys


def main() -> int:
    prompt = sys.argv[1] if len(sys.argv) > 1 else ""
    if prompt.lower().startswith("username"):
        print("oauth2")
        return 0
    token = os.environ.get(os.environ.get("AGENTKIT_TOKEN_ENV", "GITLAB_TOKEN"), "")
    if not token:
        print("agentkit-askpass: token env var not set", file=sys.stderr)
        return 1
    print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())

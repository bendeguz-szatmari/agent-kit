"""Version ordering for release versions (`1.2.3`, `v1.2.3`, `1.2.3-rc.1`, `1.2.3+build`).

Semantic-versioning precedence: the numeric release, then a pre-release sorts before the release it
precedes, pre-release identifiers compare numerically when both are numbers, otherwise as text (numbers
first); build metadata (`+...`) is ignored. No dependency on `packaging`.
"""

from __future__ import annotations

import re

VERSION_PARTS_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$")

PreKey = tuple[tuple[int, int, str], ...]


class VersionError(ValueError):
    pass


def _pre_key(pre: str | None) -> tuple[int, PreKey]:
    if not pre:
        return (1, ())  # a release sorts after all of its pre-releases
    parts = tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre.split("."))
    return (0, parts)


def version_key(version: str) -> tuple[tuple[int, int, int], tuple[int, PreKey]]:
    match = VERSION_PARTS_RE.match(version.strip())
    if match is None:
        raise VersionError(f"not a comparable version: {version!r}")
    major, minor, patch, pre = match.groups()
    return (int(major), int(minor), int(patch)), _pre_key(pre)


def compare_versions(left: str, right: str) -> int:
    """-1, 0 or 1 as left sorts before, equal to or after right."""
    a, b = version_key(left), version_key(right)
    return (a > b) - (a < b)


def is_older(version: str, than: str) -> bool:
    return compare_versions(version, than) < 0

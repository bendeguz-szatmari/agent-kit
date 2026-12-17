"""The git host ("forge") the project lives on: picks the client and the links for the profile."""

from __future__ import annotations

from agentkit.forge.base import DryRunForge, ForgeApi, ForgeError, ForgeInfo, MergeRequest
from agentkit.forge.gitlab import GitLabInfo, HttpGitLab
from agentkit.profile import Profile


def forge_info(profile: Profile) -> ForgeInfo:
    return GitLabInfo(profile.gitlab)


def http_forge(profile: Profile) -> ForgeApi:
    """The REST client for the profile's host; the token comes from the env var the profile names."""
    return HttpGitLab.from_env(profile.gitlab)


def dry_run_forge(profile: Profile) -> DryRunForge:
    return DryRunForge(forge_info(profile))


__all__ = [
    "DryRunForge",
    "ForgeApi",
    "ForgeError",
    "ForgeInfo",
    "MergeRequest",
    "dry_run_forge",
    "forge_info",
    "http_forge",
]

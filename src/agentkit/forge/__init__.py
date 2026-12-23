"""The git host ("forge") the project lives on: picks the client and the links for the profile."""

from __future__ import annotations

from agentkit.forge.base import (
    DryRunForge,
    ForgeApi,
    ForgeError,
    ForgeInfo,
    MergeRequest,
    ReviewFeedback,
    is_agent_comment,
)
from agentkit.forge.github import GitHubInfo, HttpGitHub
from agentkit.forge.gitlab import GitLabInfo, HttpGitLab
from agentkit.profile import Forge, Profile

# The profile validator guarantees the section of the profile's forge; these errors only guard the types.


def forge_info(profile: Profile) -> ForgeInfo:
    if profile.forge is Forge.GITHUB and profile.github is not None:
        return GitHubInfo(profile.github)
    if profile.forge is Forge.GITLAB and profile.gitlab is not None:
        return GitLabInfo(profile.gitlab)
    raise ForgeError(f"the profile has no {profile.forge.value} section")


def http_forge(profile: Profile) -> ForgeApi:
    """The REST client for the profile's host; the token comes from the env var the profile names."""
    if profile.forge is Forge.GITHUB and profile.github is not None:
        return HttpGitHub.from_env(profile.github)
    if profile.forge is Forge.GITLAB and profile.gitlab is not None:
        return HttpGitLab.from_env(profile.gitlab)
    raise ForgeError(f"the profile has no {profile.forge.value} section")


def dry_run_forge(profile: Profile) -> DryRunForge:
    return DryRunForge(forge_info(profile))


__all__ = [
    "DryRunForge",
    "ForgeApi",
    "ForgeError",
    "ForgeInfo",
    "MergeRequest",
    "ReviewFeedback",
    "dry_run_forge",
    "forge_info",
    "http_forge",
    "is_agent_comment",
]

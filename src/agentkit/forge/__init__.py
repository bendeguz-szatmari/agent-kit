"""The git host ("forge") the project lives on: picks the client and the links for the profile."""

from __future__ import annotations

from agentkit.forge.base import DryRunForge, ForgeApi, ForgeError, ForgeInfo, MergeRequest
from agentkit.forge.gitlab import GitLabInfo, HttpGitLab
from agentkit.profile import Forge, GitLabSection, Profile


def _gitlab(profile: Profile) -> GitLabSection:
    if profile.gitlab is None:  # the profile validator guarantees it for forge: gitlab
        raise ForgeError("the profile has no gitlab section")
    return profile.gitlab


def forge_info(profile: Profile) -> ForgeInfo:
    if profile.forge is Forge.GITLAB:
        return GitLabInfo(_gitlab(profile))
    raise ForgeError(f"forge {profile.forge.value} is not supported yet")


def http_forge(profile: Profile) -> ForgeApi:
    """The REST client for the profile's host; the token comes from the env var the profile names."""
    if profile.forge is Forge.GITLAB:
        return HttpGitLab.from_env(_gitlab(profile))
    raise ForgeError(f"forge {profile.forge.value} is not supported yet")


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

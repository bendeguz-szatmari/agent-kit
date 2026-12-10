"""Static checks on the kit's skills, agents and templates."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

KIT = Path(__file__).resolve().parents[2]
FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
STACK_WORDS = (
    "spring", "gradle", "maven", "java", "kotlin", "python", "node", "nodejs", "npm", "pnpm", "yarn",
    "react", "vue", "angular", "svelte", "nextjs", "next.js", "django", "flask", "fastapi", "rails",
    "laravel", "postgres", "postgresql", "mysql", "mongodb", "redis", "docker", "kubernetes", "aws",
    "azure", "gcp", "heroku", "vercel", "hetzner", "nginx", "playwright", "cypress", "jest", "pytest",
    "typescript", "javascript", "golang", "rust", "ruby", "php",
)  # fmt: skip


def front_matter(path: Path) -> dict[str, object]:
    match = FRONT_MATTER_RE.match(path.read_text(encoding="utf-8"))
    assert match, f"{path} has no front matter"
    data = yaml.safe_load(match.group(1))
    assert isinstance(data, dict)
    return data


@pytest.mark.parametrize("skill", ["configure-project", "plan-backlog"])
def test_skill_front_matter_parses_with_required_keys(skill: str) -> None:
    data = front_matter(KIT / "skills" / skill / "SKILL.md")

    assert data["name"] == skill
    assert isinstance(data["description"], str) and data["description"].strip()
    assert data["disable-model-invocation"] is True


@pytest.mark.parametrize("agent", sorted(p.name for p in (KIT / "agents").glob("*.md")))
def test_agents_are_stack_agnostic(agent: str) -> None:
    text = (KIT / "agents" / agent).read_text(encoding="utf-8").lower()

    found = [w for w in STACK_WORDS if re.search(rf"(?<![\w.-]){re.escape(w)}(?![\w-])", text)]

    assert found == [], f"{agent} mentions stack-specific words: {found}"


def test_product_template_is_free_form_without_todo_markers() -> None:
    text = (KIT / "templates" / "product.md").read_text(encoding="utf-8")

    assert "TODO" not in text
    assert "## Vision" in text

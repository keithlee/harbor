"""The packaged risk and review skills rate what a change does, not how big it is."""
from __future__ import annotations

from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "workflows" / "work-pipeline"
FACTORS = (
    "**Security.**",
    "**Payments and money.**",
    "**Data changes.**",
    "**Paid third-party services.**",
    "**Contract changes.**",
    "**Blast radius and reversibility.**",
    "**Protected paths.**",
)


def skill(name: str) -> str:
    return (PACKAGE / "skills" / name / "SKILL.md").read_text(encoding="utf-8")


def test_the_risk_skill_asks_every_factor_in_order() -> None:
    text = skill("risk")
    positions = [text.index(factor) for factor in FACTORS]
    assert positions == sorted(positions)
    for number, factor in enumerate(FACTORS, start=1):
        assert f"{number}. {factor}" in text


def test_the_risk_skill_does_not_count_files() -> None:
    text = skill("risk")
    assert "The number of files a change touches is not a risk factor." in text
    assert "risk_budget.max_files" in text


def test_the_risk_skill_still_specifies_the_line_harbor_parses() -> None:
    text = skill("risk")
    assert "    Risk tier: low\n" in text
    assert "<!-- harbor:risk-sha:HEAD_SHA -->" in text


def test_every_tier_is_defined_and_names_the_new_failure_kinds() -> None:
    text = skill("risk")
    tiers = text[text.index("## Tiers"):text.index("## Size is not risk")]
    for tier in ("- `high`:", "- `medium`:", "- `low`:"):
        assert tier in tiers
    high = tiers[tiers.index("- `high`:"):tiers.index("- `medium`:")]
    assert "lose or corrupt stored data" in high
    assert "paid-service spend" in high
    assert "break a consumer" in high


def test_the_reviewer_rates_on_the_same_criteria() -> None:
    text = " ".join(skill("review").split())
    for factor in ("security", "payments and money", "data changes",
                   "paid third-party services", "contract changes",
                   "blast radius", "reversibility", "protected paths"):
        assert factor in text, factor
    assert "The number of files a change touches is not a risk factor" in text

"""The reviewer posts a readable review and, separately, the bare JSON verdict.

Readability comes from the review skill, not from Harbor's parser: the
reviewer posts a plain-Markdown review for people, then a second comment whose
whole body is the JSON verdict object.  Harbor's verdict parsing
(``harbor.risk_evidence``) is unchanged: only a comment whose whole body is the
JSON object counts, from the PR's opener, for the current head.

An earlier version of this change hid the JSON inside an HTML comment under
the prose.  It was dropped because the prose and the hidden JSON could
disagree, and matching GitHub's rendering with a parser failed both ways.  The
inputs below are the ones that broke it; with the unchanged parser none of
them yields a counted approve, and none of them blocks a valid verdict.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harbor.risk_evidence import reviewer_rating

ROOT = Path(__file__).resolve().parent.parent
REVIEW_SKILL = ROOT / "workflows/work-pipeline/skills/review/SKILL.md"
HEAD = "a" * 40
DELIVERY = "sample-delivery"


def bare(verdict="approve", risk="low", **extra):
    review = {"head_sha": HEAD, "verdict": verdict, "proof_verified": True, "feedback_digest": "d",
              "risk": risk, "risk_rationale": "docs only", **extra}
    return json.dumps({"review": review})


def hidden(verdict="approve", risk="low", prefix=""):
    return f"{prefix}<!-- harbor:review-verdict\n{bare(verdict, risk)}\n-->"


def rating(*bodies):
    return reviewer_rating(
        {"author": DELIVERY, "issue_comments": [{"author": DELIVERY, "body": body, "surface": "issue"} for body in bodies]},
        HEAD,
    )


# Readable prose with a well-formed hidden approve, while people read REJECT / high.
B1 = "**Review: REJECT**\n\n- AC1: FAIL\n\n**Risk: high**\n\n" + hidden("approve", "low")
# Entity-encoded verdict JSON in the visible text.
B2 = "Result: {&quot;review&quot;: {&quot;verdict&quot;: &quot;reject&quot;}}\n\n" + hidden("approve")
# Hidden rejects a regex could miss: indented, list item, invisible prefixes, uppercase, odd fence.
B3 = [
    hidden("reject", prefix="  "),
    "- review\n  " + hidden("reject"),
    hidden("reject", prefix=" "),
    hidden("reject", prefix="​"),
    hidden("reject", prefix="﻿"),
    hidden("reject").replace("harbor:review-verdict", "HARBOR:REVIEW-VERDICT"),
    "``` a`b\n" + hidden("reject"),
]
# Ordinary comments from the same identity that mention or quote a verdict.
B4 = [
    "We changed the format:\n<!-- harbor:review-verdict --> is the marker. Thanks",
    "<details><summary>Earlier verdict</summary>\n\n" + hidden("reject") + "\n</details>",
    hidden("approve").replace(HEAD, "b" * 40) + "\nThanks!",
]


@pytest.mark.parametrize("body", [B1, B2, *B3, *B4])
def test_no_hidden_or_prose_verdict_is_ever_counted(body):
    # Alone, none of these is a verdict: the rating stays unknown, never an approve.
    assert rating(body) is None


@pytest.mark.parametrize("body", [*B3, *B4])
def test_hidden_or_prose_text_neither_vetoes_nor_blocks_a_bare_approve(body):
    # Only the bare JSON verdict comment counts, so these change nothing and
    # an unrelated comment can never block the merge gate.
    assert rating(bare("approve", "medium"), body) == "medium"


def test_a_bare_reject_still_wins_over_an_earlier_approve():
    assert rating(bare("approve"), "Readable review: AC1 FAIL", bare("reject")) is None


def test_skill_example_verdict_parses_and_skill_describes_two_comments():
    text = REVIEW_SKILL.read_text(encoding="utf-8")
    flat = " ".join(text.split())
    example = next(line.strip() for line in text.splitlines() if line.strip().startswith('{"review"') and "one short sentence" in line)
    filled = json.loads(example)
    filled["review"].update(head_sha=HEAD, verdict="approve", risk="low", risk_rationale="Docs only.")
    assert rating(json.dumps(filled)) == "low"
    assert set(filled["review"]) == {"head_sha", "verdict", "proof_verified", "feedback_digest", "risk", "risk_rationale"}
    assert "Post TWO PR conversation comments" in flat
    assert "plain Markdown with no JSON" in flat.replace("Plain Markdown", "plain Markdown")
    assert "Harbor never parses this comment" in flat
    assert "Only the verdict comment counts" in flat
    assert "The two comments must agree" in flat
    assert "harbor:review-verdict" not in text


def test_every_doc_that_describes_the_verdict_agrees():
    from harbor.cli import CHILD_AGENT_INSTRUCTIONS

    sources = {
        "delivery skill": (ROOT / "workflows/work-pipeline/skills/delivery/SKILL.md").read_text(encoding="utf-8"),
        "configurable-workflows": (ROOT / "docs/configurable-workflows.md").read_text(encoding="utf-8"),
        "launch prompt": CHILD_AGENT_INSTRUCTIONS,
        "review skill": REVIEW_SKILL.read_text(encoding="utf-8"),
    }
    for name, text in sources.items():
        flat = " ".join(text.split())
        assert "harbor:review-verdict" not in flat, name
        assert "readable review" in flat, name
    for name in ("delivery skill", "launch prompt"):
        flat = " ".join(sources[name].split())
        assert "readable review comment that comes before each JSON verdict" in flat, name
    docs = " ".join(sources["configurable-workflows"].split())
    assert "Only the verdict comment counts" in docs
    assert "whose whole body is that JSON object" in docs

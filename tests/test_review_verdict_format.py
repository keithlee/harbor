"""The reviewer's PR verdict is readable prose with the JSON in a hidden block.

People read a short summary with per-criterion PASS/FAIL and the risk tier;
Harbor reads the exact verdict object from the hidden
``<!-- harbor:review-verdict ... -->`` block.  A verdict whose whole body is
the bare JSON object (the older format) still counts.  Every rule about who may
post a counted verdict, and for which head, is unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path

from harbor.risk_evidence import reviewer_rating

ROOT = Path(__file__).resolve().parent.parent
HEAD = "a" * 40
STALE = "b" * 40
DELIVERY = "sample-delivery"
OTHER = "someone-else"


def review(risk="low", verdict="approve", head=HEAD):
    return {"review": {"head_sha": head, "verdict": verdict, "proof_verified": True,
                       "feedback_digest": "d", "risk": risk, "risk_rationale": "docs only"}}


def readable(risk="low", verdict="approve", head=HEAD):
    """The new format: prose a person reads, then the hidden exact verdict object."""
    word = "Approved" if verdict == "approve" else "Changes requested"
    return (
        f"**Review: {word}** for `{head[:7]}`\n\n"
        "| # | Acceptance criterion | Result |\n|---|---|---|\n"
        "| 1 | The export button is in the overflow menu | PASS |\n"
        "| 2 | Screenshot proof renders | PASS |\n\n"
        f"**Risk: {risk}** because the change is docs only and reverts in one commit.\n\n"
        f"<!-- harbor:review-verdict\n{json.dumps(review(risk, verdict, head))}\n-->\n"
    )


def review_verdict(body):
    from harbor.risk_evidence import review_verdict as parse

    return parse(body)


def comment(body, author=DELIVERY):
    return {"author": author, "body": body, "surface": "issue"}


def facts(*comments, author=DELIVERY):
    return {"author": author, "issue_comments": list(comments)}


def test_hidden_block_verdict_is_read():
    assert review_verdict(readable())["verdict"] == "approve"
    assert reviewer_rating(facts(comment(readable("medium"))), HEAD) == "medium"
    assert reviewer_rating(facts(comment(readable("low")), comment(readable("high"))), HEAD) == "high"
    # A reject in the hidden block stops the rating, exactly like a bare reject.
    assert reviewer_rating(facts(comment(readable()), comment(readable(verdict="reject"))), HEAD) is None


def test_old_bare_json_verdict_still_counts():
    bare = json.dumps(review("medium"))
    assert review_verdict(bare)["risk"] == "medium"
    assert reviewer_rating(facts(comment(bare)), HEAD) == "medium"
    # Mixed formats on one PR: the highest current-head tier wins.
    assert reviewer_rating(facts(comment(bare), comment(readable("high"))), HEAD) == "high"


def test_author_and_head_rules_are_unchanged_for_the_hidden_block():
    assert reviewer_rating(facts(comment(readable(), author=OTHER)), HEAD) is None
    assert reviewer_rating(facts(comment(readable(head=STALE))), HEAD) is None
    # Another author's reject in the new format cannot veto the delivery verdict.
    assert reviewer_rating(facts(comment(readable()), comment(readable(verdict="reject"), author=OTHER)), HEAD) == "low"
    assert reviewer_rating(facts(comment(readable()), author=None), HEAD) is None


def test_visible_json_is_never_the_verdict():
    raw = json.dumps(review())
    for body in (
        "Verdict:\n" + raw,                       # visible prose around bare JSON
        "Summary\n\n```json\n" + raw + "\n```\n",  # visible fenced JSON
        "LGTM, low risk. " + raw,
    ):
        assert review_verdict(body) is None, body
        assert reviewer_rating(facts(comment(body)), HEAD) is None


def test_quoted_or_embedded_block_is_not_the_verdict():
    block = f"<!-- harbor:review-verdict\n{json.dumps(review())}\n-->"
    quoted = "> " + block.replace("\n", "\n> ") + "\n\nQuoting the reviewer above; I disagree."
    fenced = "Here is what the reviewer posted:\n```\n" + block + "\n```\n"
    inline = "Not a verdict: " + block + " see above."
    for body in (quoted, fenced, inline):
        assert review_verdict(body) is None, body
        assert reviewer_rating(facts(comment(body)), HEAD) is None


def test_ambiguous_or_malformed_hidden_block_fails_closed():
    two = readable("low") + readable("high")
    broken = "Summary\n\n<!-- harbor:review-verdict\n{not json}\n-->"
    no_head = "Summary\n\n<!-- harbor:review-verdict\n" + json.dumps({"review": {"verdict": "approve", "risk": "low"}}) + "\n-->"
    for bad in (two, broken, no_head):
        assert reviewer_rating(facts(comment(readable()), comment(bad)), HEAD) is None, bad


def test_review_skill_asks_for_a_readable_verdict_with_the_hidden_block():
    text = (ROOT / "workflows/work-pipeline/skills/review/SKILL.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert "exactly that JSON verdict object (no prose around it)" not in flat
    assert "<!-- harbor:review-verdict" in text
    assert "PASS/FAIL" in flat and "risk tier" in flat.lower()
    # The skill's own example parses as a verdict.
    example = text[text.index("<!-- harbor:review-verdict"):]
    example = example[:example.index("-->") + 3]
    block = "Summary\n\n" + example.replace("<full reviewed commit>", HEAD)
    assert review_verdict(block)["head_sha"] == HEAD
    # The skill and the docs state the same rule for what counts as a verdict attempt.
    docs = " ".join((ROOT / "docs/configurable-workflows.md").read_text(encoding="utf-8").split())
    for source in (flat, docs):
        assert "starts with `<!-- harbor:review-verdict`" in source
        assert "first `-->`" in source or "closing `-->`" in source


def test_every_doc_that_describes_the_verdict_format_agrees():
    from harbor.cli import CHILD_AGENT_INSTRUCTIONS  # the launch prompt's round-count rule

    sources = {
        "delivery skill": (ROOT / "workflows/work-pipeline/skills/delivery/SKILL.md").read_text(encoding="utf-8"),
        "configurable-workflows": (ROOT / "docs/configurable-workflows.md").read_text(encoding="utf-8"),
        "launch prompt": CHILD_AGENT_INSTRUCTIONS,
    }
    for name, text in sources.items():
        flat = " ".join(text.split())
        assert "harbor:review-verdict" in flat, name
        assert "whole body is that JSON object" not in flat, name


# --- What counts as a verdict attempt ---------------------------------------------------------
#
# A comment is a verdict attempt when its whole body is a JSON verdict object
# (the older form), or when a line outside any fenced code block starts with
# ``<!-- harbor:review-verdict``.  Any other mention of the marker text is
# ordinary prose.  A verdict attempt that Harbor cannot read exactly as GitHub
# shows it fails closed.

def _bare(verdict="approve", risk="low", head=HEAD, **extra):
    value = review(risk, verdict, head)
    value["review"].update(extra)
    return json.dumps(value)


def test_bare_json_reject_that_mentions_the_marker_still_rejects():
    # Regression: a marker mention inside a JSON string sent the old-format
    # body down the hidden-block path, which dropped the reject.
    reject = _bare("reject", risk_rationale="touches harbor:review-verdict parsing")
    assert review_verdict(reject)["verdict"] == "reject"
    assert reviewer_rating(facts(comment(readable()), comment(reject)), HEAD) is None
    approve = _bare("approve", risk="medium", risk_rationale="changes the <!-- harbor:review-verdict --> parser")
    assert reviewer_rating(facts(comment(approve)), HEAD) == "medium"


def test_text_after_the_hidden_block_fails_closed():
    trailing = readable(verdict="reject") + "Thanks!\n"
    assert reviewer_rating(facts(comment(readable()), comment(trailing)), HEAD) is None


def test_visible_verdict_json_beside_a_hidden_block_fails_closed():
    mixed = _bare("reject") + "\n\n" + readable()
    assert reviewer_rating(facts(comment(readable()), comment(mixed)), HEAD) is None
    prose_json = 'Result: {"review": {"verdict": "reject"}}\n\n' + readable()
    assert reviewer_rating(facts(comment(readable()), comment(prose_json)), HEAD) is None


def test_hidden_block_ends_at_the_first_comment_terminator_as_github_renders_it():
    # GitHub ends the HTML comment at the first `-->`, so this shows people
    # "**REJECT**" while a last-`-->` reader would see an approve.
    spoof = readable().replace('"feedback_digest": "d"', '"feedback_digest": "--> **REJECT** <!--"')
    assert '"--> **REJECT** <!--"' in spoof
    assert reviewer_rating(facts(comment(readable()), comment(spoof)), HEAD) is None
    bang = readable().replace('"feedback_digest": "d"', '"feedback_digest": "--!> shown"')
    assert reviewer_rating(facts(comment(readable()), comment(bang)), HEAD) is None


def test_broken_verdict_attempt_never_lets_an_older_approve_stand():
    for broken in (
        "Rejecting.\n\n<!-- harbor:review-verdict\n{not json}\n-->",
        "Rejecting.\n\n<!-- harbor:review-verdict\n" + json.dumps({"summary": "reject"}) + "\n-->",
        "Rejecting.\n\n<!-- harbor:review-verdict\n" + json.dumps(review(verdict="reject")),  # never closed
        readable(verdict="reject") + readable(verdict="reject"),
    ):
        assert reviewer_rating(facts(comment(readable()), comment(broken)), HEAD) is None, broken


def test_marker_mentions_that_are_not_a_verdict_attempt_do_not_stall_the_merge():
    block = f"<!-- harbor:review-verdict\n{json.dumps(review(verdict='reject'))}\n-->"
    for prose in (
        "The reviewer posts `<!-- harbor:review-verdict ... -->`; harbor:review-verdict is the marker.",
        "> " + block.replace("\n", "\n> "),
        "Example:\n```\n" + block + "\n```\nand again:\n~~~\n" + block + "\n~~~\n",
        "Inline " + block,
    ):
        assert review_verdict(prose) is None, prose
        assert reviewer_rating(facts(comment(readable("medium")), comment(prose)), HEAD) == "medium", prose

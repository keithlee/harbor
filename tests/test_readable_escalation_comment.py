"""The Linear escalation comment is short and readable, and is edited in place.

A builder that parks on a question gets one Linear comment a person can answer
from: the question, numbered options, the recommendation, one line of evidence
and how to reply.  Harbor's own bookkeeping (what it searched, why triage could
not answer, prior attempts) stays in the ledger and is printed by ``/why``.
When the builder rewords its still-open question, Harbor edits its existing
comment instead of posting a near-duplicate.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from harbor.clients.linear import LinearClient, LinearClientError
from harbor.console import Console
from harbor.db import HarborDB
from harbor.unblock import UnblockLadder

TICKET = "SAMPLE-1"
ISSUE = "linear-sample-1"
QUESTION = (
    "Should the export button live in the toolbar or in the overflow menu? "
    "The ticket says toolbar but the design note says overflow menu."
)
OPTIONS = [
    "Put the export button in the toolbar, as the ticket says.",
    "Put the export button in the overflow menu, as the design note says.",
    "Show it in both places until the owner decides.",
]
RECOMMENDATION = "Put the export button in the overflow menu, as the design note says."
EVIDENCE = (
    "The ticket description says 'toolbar' but docs/design-note.md:12 says 'overflow menu'.\n"
    "Second line of evidence that a person does not need in the comment."
)


def run(awaitable):
    return asyncio.run(awaitable)


def ticket(comments: int = 30) -> dict:
    # Thirty earlier comments that mention the question's words, so rung-1
    # triage searches (and the old comment listed) thirty sources.
    return {
        "identifier": TICKET,
        "id": ISSUE,
        "title": "Export button",
        "state": "In Progress",
        "linear_comments": [
            {"id": f"00000000-0000-0000-0000-{index:012d}", "body": f"Export button placement note {index}: toolbar or overflow menu?"}
            for index in range(comments)
        ],
    }


def blocker(question: str = QUESTION, options: list[str] | None = None) -> dict:
    return {
        "blocker": {
            "kind": "conflicting_instruction",
            "question": question,
            "options": list(OPTIONS if options is None else options),
            "recommendation": RECOMMENDATION,
            "recommended_option_index": 1,
            "evidence": EVIDENCE,
        }
    }


class LinearFake:
    """Records created and edited comments; ``update_comment`` can be made to fail."""

    def __init__(self, *, update_error: Exception | None = None, update_result: object = "ok"):
        self.comments: list[tuple[str, str]] = []
        self.ids: list[str] = []
        self.edits: list[tuple[str, str]] = []
        self.states: list[tuple[str, str]] = []
        self.update_error = update_error
        self.update_result = update_result

    async def create_comment(self, issue_id, body):
        self.comments.append((issue_id, body))
        comment_id = f"comment-{len(self.comments)}"
        self.ids.append(comment_id)
        return {"success": True, "comment": {"id": comment_id, "body": body}}

    async def update_comment(self, comment_id, body):
        if self.update_error is not None:
            raise self.update_error
        self.edits.append((comment_id, body))
        if self.update_result == "ok":
            return {"success": True, "comment": {"id": comment_id, "body": body}}
        return self.update_result

    async def update_issue_state(self, issue_id, state):
        self.states.append((issue_id, state))
        return {"success": True}


def ladder(db, linear):
    return UnblockLadder(db, linear=linear, repo_path=None, remediation_executor=lambda command: False)


def park(db, linear, **kwargs):
    result = run(ladder(db, linear).handle(ticket(), {"id": "builder-session"}, blocker(**kwargs)))
    assert result.rung == 2 and result.action == "park", result
    return result


# --- AC1: the comment is readable --------------------------------------------------------------


def test_escalation_comment_is_short_and_has_only_what_a_person_needs(tmp_path: Path):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    try:
        result = park(db, linear)
        [(issue, body)] = linear.comments
        escalation_id = result.escalation["id"]
        assert issue == ISSUE
        # The fixture really is the shape of the noisy comment: 30 sources searched.
        assert len(result.searched) == 30
        assert len(body) < 1000, (len(body), body)

        first = body.splitlines()[0]
        assert "blocked" in first.lower() and "answer" in first.lower() and TICKET in first
        assert QUESTION in body
        # Options are a numbered Markdown list, not a JSON array.
        for number, option in enumerate(OPTIONS, start=1):
            assert f"\n{number}. {option}" in body
        assert RECOMMENDATION in body
        # At most one short line of evidence.
        assert "docs/design-note.md:12" in body
        assert "Second line of evidence" not in body
        # How to answer: an `Answer:` reply or the console command.
        assert "`Answer:`" in body and f"/answer {escalation_id} <answer>" in body
        # No ledger dump or ladder jargon.
        for noise in ("rung", "deterministic remediation", "Searched", "Reason:", "Prior attempts",
                      "#comment-", '["', "triage"):
            assert noise not in body, noise
        # The marker that ties the comment to its escalation is kept but hidden.
        assert f"<!-- harbor:escalation:{escalation_id} -->" in body
        visible = re.sub(r"<!--.*?-->", "", body, flags=re.S)
        assert "harbor:escalation" not in visible
    finally:
        db.close()


def test_comment_without_options_or_recommendation_omits_those_sections(tmp_path: Path):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    try:
        value = blocker(options=[])
        value["blocker"].update(recommendation=None, recommended_option_index=None, evidence=None)
        result = run(ladder(db, linear).handle(ticket(), {"id": "builder-session"}, value))
        assert result.rung == 2
        [(_, body)] = linear.comments
        assert QUESTION in body
        assert "Options" not in body and "Recommend" not in body and "Evidence" not in body
        assert "`Answer:`" in body
    finally:
        db.close()


# --- AC2: the details stay in the ledger and /why prints them -------------------------------------


def test_why_prints_reason_searched_and_prior_attempts_from_the_ledger(tmp_path: Path):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    try:
        result = park(db, linear)
        escalation_id = result.escalation["id"]
        row = next(item for item in db.escalations() if item["id"] == escalation_id)
        assert row["reason"] and len(row["searched"]) == 30

        supervisor = SimpleNamespace(db=db, on_update=None, on_heartbeat=None, read_only=True)
        console = Console(supervisor, output=lambda message: None)
        assert "/why <escalation-id>" in console.help_text()
        text = run(console.handle_command(f"/why {escalation_id}"))
        assert f"#{escalation_id}" in text and TICKET in text
        assert QUESTION in text
        assert f"Reason: {row['reason']}" in text
        assert "Prior attempts:" in text
        assert "Searched (30):" in text
        assert f"linear:{TICKET}#comment-00000000-0000-0000-0000-000000000029" in text

        assert "Usage: /why" in run(console.handle_command("/why"))
        assert "no escalation #999999" in run(console.handle_command("/why 999999"))
    finally:
        db.close()


def test_why_is_documented_in_the_readme():
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    assert "| `/why <escalation-id>` |" in readme


# --- AC3: a reworded open question edits the existing comment ------------------------------------


def test_reworded_open_question_edits_the_existing_comment(tmp_path: Path):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    try:
        first = park(db, linear)
        reworded = QUESTION.replace("Should", "Where should").replace(" live in the toolbar or in the overflow menu?", " go?")
        second = park(db, linear, question=reworded, options=OPTIONS[:2])
        assert len(linear.comments) == 1, "a reworded open question must not post a second comment"
        [(comment_id, body)] = linear.edits
        assert comment_id == linear.ids[0]
        assert reworded in body and OPTIONS[2] not in body
        assert f"<!-- harbor:escalation:{second.escalation['id']} -->" in body
        assert first.escalation["id"] != second.escalation["id"]
        assert "comment_edited" in second.linear_writes
        # The edited comment is still recognised as Harbor's own, so it never
        # wakes the builder as a human instruction.
        assert db.comment_receipt_exists(ISSUE, comment_id=comment_id)
    finally:
        db.close()


def test_answer_routes_to_the_current_escalation_after_an_edit(tmp_path: Path):
    from harbor.supervisor import Supervisor

    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    try:
        park(db, linear)
        second = park(db, linear, question=QUESTION + " (refined)")
        assert linear.edits and len(linear.comments) == 1
        later = (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat()
        wake = SimpleNamespace(
            ticket={"identifier": TICKET},
            facts={"linear_comment": {"id": "reply-1", "body": "Answer: overflow menu", "created_at": later}},
        )
        fake = SimpleNamespace(
            db=db, project="SampleProject", blocker_policy=SimpleNamespace(authorized_authors=()),
            _wake_ticket_identifier=lambda value: TICKET,
        )
        Supervisor._record_linear_reply(fake, wake)
        rows = {row["id"]: row for row in db.escalations()}
        assert rows[second.escalation["id"]]["status"] == "answered"
        assert all(row["status"] != "open" for row in rows.values())
    finally:
        db.close()


@pytest.mark.parametrize("failure", [
    {"update_error": LinearClientError("Entity not found: Comment")},
    {"update_error": RuntimeError("network down")},
    {"update_result": {"success": False}},
])
def test_failed_edit_falls_back_to_a_new_comment_and_keeps_the_escalation(tmp_path: Path, failure):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake(**failure)
    try:
        park(db, linear)
        second = park(db, linear, question=QUESTION + " (refined)")
        assert len(linear.comments) == 2
        assert f"<!-- harbor:escalation:{second.escalation['id']} -->" in linear.comments[1][1]
        assert "comment" in second.linear_writes
        open_rows = db.open_escalations([TICKET])
        assert [row["id"] for row in open_rows] == [second.escalation["id"]]
        # A third rewording edits the fallback comment, the newest one.
        linear.update_error, linear.update_result = None, "ok"
        third = park(db, linear, question=QUESTION + " (refined again)")
        assert len(linear.comments) == 2
        assert linear.edits[-1][0] == linear.ids[1]
        assert f"<!-- harbor:escalation:{third.escalation['id']} -->" in linear.edits[-1][1]
    finally:
        db.close()


def test_answered_escalation_gets_a_new_comment_for_the_next_question(tmp_path: Path):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    try:
        first = park(db, linear)
        db.update_escalation(first.escalation["id"], status="answered")
        park(db, linear, question="A different question about the export file name?")
        assert len(linear.comments) == 2 and linear.edits == []
    finally:
        db.close()


def test_linear_client_update_comment_sends_comment_update():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if payload["variables"]["id"] == "gone":
            return httpx.Response(200, json={"errors": [{"message": "Entity not found: Comment"}]})
        if payload["variables"]["id"] == "refused":
            return httpx.Response(200, json={"data": {"commentUpdate": {"success": False}}})
        return httpx.Response(200, json={"data": {"commentUpdate": {
            "success": True, "comment": {"id": payload["variables"]["id"], "body": payload["variables"]["body"]}}}})

    async def scenario():
        client = LinearClient("lin_test_dummy", transport=httpx.MockTransport(handler))
        try:
            result = await client.update_comment("comment-1", "new body")
            assert result["comment"]["id"] == "comment-1"
            assert "commentUpdate" in requests[0]["query"]
            assert requests[0]["variables"] == {"id": "comment-1", "body": "new body"}
            with pytest.raises(LinearClientError):
                await client.update_comment("gone", "new body")
            with pytest.raises(LinearClientError):
                await client.update_comment("refused", "new body")
            with pytest.raises(ValueError):
                await client.update_comment("", "new body")
            with pytest.raises(ValueError):
                await client.update_comment("comment-1", "  ")
        finally:
            await client.aclose()

    run(scenario())


def test_repeat_of_the_open_question_neither_posts_nor_edits(tmp_path: Path):
    # The same open question asked again (whitespace and case aside) stays
    # parked on its escalation: no new row, no new comment and no edit.
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    try:
        first = park(db, linear)
        again = park(db, linear, question="  " + QUESTION.upper() + "  ")
        assert again.escalation["id"] == first.escalation["id"]
        assert len(linear.comments) == 1 and linear.edits == []
        assert again.linear_writes == ()
    finally:
        db.close()


# --- A re-ask of the open question with changed options -----------------------------------------


class Notices(list):
    def __call__(self, message):
        self.append(message)


def test_reask_with_changed_options_edits_the_comment_without_a_new_escalation(tmp_path: Path):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    notices = Notices()
    try:
        first = run(UnblockLadder(db, linear=linear, notifier=notices, repo_path=None,
                                  remediation_executor=lambda command: False).handle(
            ticket(), {"id": "builder-session"}, blocker()))
        assert len(notices) == 1
        changed = blocker(options=["Toolbar only.", "Overflow only."])
        again = run(UnblockLadder(db, linear=linear, notifier=notices, repo_path=None,
                                  remediation_executor=lambda command: False).handle(
            ticket(), {"id": "builder-session"}, changed))
        # Same open escalation: no new row, comment or notification ...
        assert again.escalation["id"] == first.escalation["id"]
        assert [row["id"] for row in db.escalations(TICKET)] == [first.escalation["id"]]
        assert len(linear.comments) == 1 and len(notices) == 1
        # ... but the one comment now shows the builder's current options.
        [(comment_id, body)] = linear.edits
        assert comment_id == linear.ids[0]
        assert "\n1. Toolbar only.\n2. Overflow only." in body and OPTIONS[2] not in body
        assert f"<!-- harbor:escalation:{first.escalation['id']} -->" in body
        assert again.linear_writes == ("comment_edited",)
        # Asking it again unchanged writes nothing at all.
        third = park_again(db, linear, changed)
        assert len(linear.edits) == 1 and len(linear.comments) == 1 and third.linear_writes == ()
    finally:
        db.close()


def park_again(db, linear, value, question_variant=None):
    if question_variant is not None:
        value = {"blocker": {**value["blocker"], "question": question_variant}}
    return run(ladder(db, linear).handle(ticket(), {"id": "builder-session"}, value))


def test_identical_reask_writes_nothing_even_with_whitespace_and_case_changes(tmp_path: Path):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake()
    try:
        park(db, linear)
        again = park_again(db, linear, blocker(), question_variant="  " + QUESTION.upper())
        assert again.linear_writes == () and linear.edits == [] and len(linear.comments) == 1
    finally:
        db.close()


def test_failed_edit_on_a_reask_falls_back_to_a_new_comment(tmp_path: Path):
    db = HarborDB(tmp_path / "harbor.db")
    linear = LinearFake(update_error=LinearClientError("Entity not found: Comment"))
    try:
        first = park(db, linear)
        again = park_again(db, linear, blocker(options=["Toolbar only.", "Overflow only."]))
        assert again.linear_writes == ("comment",)
        assert len(linear.comments) == 2 and "\n1. Toolbar only." in linear.comments[1][1]
        assert [row["id"] for row in db.open_escalations([TICKET])] == [first.escalation["id"]]
    finally:
        db.close()

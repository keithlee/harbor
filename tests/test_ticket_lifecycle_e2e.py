"""One ticket from Todo to merged, through the real supervisor (see ``lifecycle_mock``).

Run ``uv run pytest tests/test_ticket_lifecycle_e2e.py -s`` to print the timeline.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from harbor.linear_feedback import pending as pending_linear_feedback
from lifecycle_mock import ANSWER, MAX_ROUNDS, QUESTION, SESSION, TICKET, Mock


@pytest.fixture
def play(tmp_path, monkeypatch):
    """Run a scenario against a fresh mock and return it for assertions."""

    mocks: list[Mock] = []

    def run(scenario: Any, **options: Any) -> Mock:
        mock = Mock(tmp_path, monkeypatch, **options)
        mocks.append(mock)

        async def go() -> None:
            await mock.start()
            try:
                await scenario(mock)
            finally:
                print("\n" + "\n".join(mock.world.timeline))
                await mock.stop()

        asyncio.run(go())
        return mock

    yield run
    for mock in mocks:
        mock.close()


async def to_open_pr(mock: Mock) -> None:
    """Ticket created, builder blocked, First Mate resolves, builder opens the PR."""

    mock.world.create_ticket("Add a greeting banner", "The banner must say Welcome aboard.")
    await mock.cycle()
    assert mock.world.pr is not None, mock.supervisor.last_error
    await mock.cycle()  # Harbor observes the new PR


async def three_feedback_rounds(mock: Mock) -> None:
    mock.world.github_comment("Please end the banner with a full stop.")
    await mock.cycle()
    mock.world.linear_comment("Also mention the ship's name in the banner.")
    await mock.cycle()
    mock.world.github_comment("The second line should be title case.", review=True)
    await mock.cycle()
    await mock.cycle()  # replies are receipted on the next observation


def test_low_risk_ticket_is_unblocked_reworked_three_times_and_merged(play):
    async def scenario(mock: Mock) -> None:
        await to_open_pr(mock)
        await three_feedback_rounds(mock)
        assert not mock.world.merged(), "nothing merges while CI is still running"
        mock.world.finish_ci("SUCCESS")
        await mock.cycle()

    mock = play(scenario)
    world, db = mock.world, mock.db

    # Blocked, then resolved by First Mate with a citation, in the same builder session.
    [escalation] = db.escalations()
    assert (escalation["question"], escalation["rung_resolved"]) == (QUESTION, 1)
    assert escalation["citation"].startswith(f"ticket:{TICKET}")
    assert escalation["answer"] == ANSWER and mock.pager.sent == [], "First Mate resolved it; nobody was paged"
    assert len(mock.mate.prompts) == 1
    assert len({row[0] for row in db.connection.execute("SELECT id FROM runs WHERE ticket=?", (TICKET,))}) == 1
    first, *later = mock.builder.launches
    assert first[:2] != ["exec", "resume"] and len(later) >= 5
    assert all(argv[:3] == ["exec", "resume", SESSION] for argv in later), "every later turn resumes the one session"

    # Three rounds, one per channel Harbor watches, each a real commit on the PR branch.
    # The builder acts only on feedback Harbor's instruction names, so each round is a detection by Harbor.
    assert mock.builder.rounds == MAX_ROUNDS and mock.builder.round_channels == ["github", "linear", "github"]
    kinds = [row[0] for row in db.connection.execute("SELECT kind FROM reengagement_events WHERE ticket=?", (TICKET,))]
    assert "linear-comment" in kinds, kinds
    # The builder answers on Linear with `harbor linear comment`, which receipts its reply,
    # so Harbor re-engages it for the owner's comment and never for its own reply.
    woken_for = [json.loads(row[0])["comment"]["id"] for row in db.connection.execute(
        "SELECT payload_json FROM reengagement_events WHERE ticket=? AND kind='linear-comment'", (TICKET,))]
    builder_replies = [c["id"] for c in world.issues[TICKET]["comments"]["nodes"] if c["user"]["name"] == "builder"]
    assert builder_replies and not set(woken_for) & set(builder_replies), (woken_for, builder_replies)
    assert woken_for == [c["id"] for c in world.issues[TICKET]["comments"]["nodes"] if c["user"]["name"] == "owner"]
    assert sum("resumes the builder: a Linear comment" in line for line in world.timeline) == 1, world.timeline
    assert mock.main_log()[:4] == [
        f"{TICKET}: address feedback, round 3", f"{TICKET}: address feedback, round 2",
        f"{TICKET}: address feedback, round 1", f"{TICKET}: add the banner",
    ]

    # Every piece of human feedback got its receipted reply.
    assert mock.supervisor.pr_event_processor.pending_comments() == []
    owner_comments = {c["id"] for c in world.issues[TICKET]["comments"]["nodes"] if c["user"]["name"] == "owner"}
    assert owner_comments and not owner_comments & {item["id"] for item in pending_linear_feedback(world.issues[TICKET])}

    # Merged only once the real gate said ready: low risk and green CI at the final head.
    assert world.merged() and world.issues[TICKET]["state"]["name"] == "Done"
    assert mock.builder.gate_reasons[-1] == "configured requirements satisfied"
    assert all("required CI not green" in reason for reason in mock.builder.gate_reasons[:-1])
    assert mock.run()["status"] == "completed"
    assert not mock.worktree().exists(), "Harbor removes the worktree after the merge it observed"


def test_medium_risk_ticket_is_never_merged_automatically(play):
    async def scenario(mock: Mock) -> None:
        await to_open_pr(mock)
        mock.world.finish_ci("SUCCESS")
        await mock.cycle()

    mock = play(scenario, reviewer_risk="medium")
    assert not mock.world.merged()
    assert "risk is not eligible for automatic merge" in mock.builder.gate_reasons[-1]
    run = mock.run()
    assert (run["status"], run["waiting_on"]) == ("waiting", "human")
    assert mock.worktree().is_dir(), "a parked ticket keeps its worktree"


def test_low_risk_ticket_with_failing_tests_is_not_merged(play):
    async def scenario(mock: Mock) -> None:
        await to_open_pr(mock)
        mock.world.finish_ci("FAILURE")
        await mock.cycle()

    mock = play(scenario)
    assert not mock.world.merged()
    assert "required CI not green" in mock.builder.gate_reasons[-1]
    assert mock.main_log() == ["initial"]


def test_a_fourth_round_is_refused_and_goes_to_the_owner(play):
    async def scenario(mock: Mock) -> None:
        await to_open_pr(mock)
        await three_feedback_rounds(mock)
        mock.world.github_comment("One more thing: make it blue.")
        await mock.cycle()
        mock.world.finish_ci("SUCCESS")
        await mock.cycle()

    mock = play(scenario)
    assert mock.builder.rounds == MAX_ROUNDS and not mock.world.merged()
    open_questions = mock.db.open_escalations([TICKET])
    assert [row["rung_resolved"] for row in open_questions] == [2]
    assert "used 3 review rounds" in open_questions[0]["question"]
    assert any(TICKET in message for message in mock.pager.sent), "the owner is paged for the fourth round"


def test_medium_risk_ticket_merges_after_the_owner_approves_its_head(play):
    async def scenario(mock: Mock) -> None:
        await to_open_pr(mock)
        mock.world.finish_ci("SUCCESS")
        await mock.cycle()
        assert not mock.world.merged()
        # Harbor trusts an `lgtm` only when no builder run could have posted it:
        # more than a minute after the builder last stopped.
        mock.world.later(120)
        mock.world.github_comment("lgtm", author="sample-owner", association="OWNER")
        await mock.cycle()

    mock = play(scenario, reviewer_risk="medium")
    assert mock.world.merged(), mock.builder.gate_reasons
    assert "owner approval comment" in mock.builder.gate_reasons[-1]
    assert "waived: risk is not eligible for automatic merge" in mock.builder.gate_reasons[-1]
    assert not mock.worktree().exists()

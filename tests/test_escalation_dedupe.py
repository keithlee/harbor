"""A builder that re-asks an open question is not re-escalated or re-resumed.

Regression for a live ledger: a resumed builder that blocked again with the
same question got a new escalation row, a new Linear comment and a new
notification every time (53 rows for 18 distinct questions, one question 20
times in 18 minutes), and First Mate recovery called its model on a timer even
when nothing about the run had changed (794 of 808 calls returned ``wait``).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
import time
from pathlib import Path

import pytest

from harbor import first_mate_recovery as recovery
from harbor.db import HarborDB
from harbor.unblock import UnblockLadder

from test_first_mate_recovery import Mate, ledger, monitor, supervisor_for

TICKET = "SAMPLE-1"


def run(awaitable):
    return asyncio.run(awaitable)


def ticket(**extra):
    value = {"identifier": TICKET, "id": "linear-sample-1", "title": "Blocked", "state": "In Progress"}
    value.update(extra)
    return value


class LinearFake:
    def __init__(self):
        self.comments: list[tuple[str, str]] = []
        self.states: list[tuple[str, str]] = []

    async def create_comment(self, issue_id, body):
        self.comments.append((issue_id, body))
        return {"comment": {"id": f"comment-{len(self.comments)}"}}

    async def update_issue_state(self, issue_id, state):
        self.states.append((issue_id, state))
        return {"success": True}


class Harness:
    """The real unblock ladder over a real ledger, with recording fakes."""

    def __init__(self, path: Path, *, workflow=None):
        self.db = HarborDB(path)
        self.linear = LinearFake()
        self.notices: list[str] = []
        self.resumed: list[tuple[str, str]] = []

        async def resume(run_id, prompt):
            self.resumed.append((run_id, prompt))
            return True

        self.ladder = UnblockLadder(self.db, linear=self.linear, notifier=self.notices.append, resumer=resume)
        if workflow is not None:
            self.ladder.workflow = workflow

    def block(self, question: str, *, kind: str = "env_blocker", run_id: str = "run-1"):
        final = {"status": "blocked", "summary": "blocked", "blocker": {"kind": kind, "question": question}}
        return run(self.ladder.handle(ticket(), {"id": run_id}, final))

    def close(self):
        self.db.close()


QUESTION = "Can the builder be given write access to the sample fixtures directory?"


def test_repeat_of_an_open_question_records_comments_and_notifies_nothing_new(tmp_path):
    harness = Harness(tmp_path / "harbor.db")
    try:
        first = harness.block(QUESTION)
        assert first.action == "park"
        [row] = harness.db.escalations(TICKET)
        assert row["status"] == "open" and row["rung_resolved"] == 2
        assert len(harness.linear.comments) == 1 and len(harness.notices) == 1
        # Whitespace and case differences are the same question.
        for variant in (QUESTION, "  can the BUILDER be given write access\nto the sample fixtures directory?  "):
            again = harness.block(variant)
            assert again.action == "park" and not again.resumed
            assert again.escalation is not None and again.escalation["id"] == row["id"]
        assert [item["id"] for item in harness.db.escalations(TICKET)] == [row["id"]]
        assert harness.db.escalations(TICKET)[0]["status"] == "open"  # not superseded by its own repeat
        assert len(harness.linear.comments) == 1
        assert len(harness.notices) == 1
        assert harness.resumed == []
    finally:
        harness.close()


def test_open_question_on_another_ticket_does_not_suppress_this_one(tmp_path):
    harness = Harness(tmp_path / "harbor.db")
    try:
        harness.db.record_escalation("SAMPLE-2", "run-2", "env_blocker", QUESTION, 2, status="open")
        harness.block(QUESTION)
        assert len(harness.db.escalations(TICKET)) == 1
        assert len(harness.linear.comments) == 1 and len(harness.notices) == 1
    finally:
        harness.close()


def test_first_escalation_of_a_new_question_is_unchanged(tmp_path):
    harness = Harness(tmp_path / "harbor.db")
    try:
        result = harness.block(QUESTION)
        assert result.rung == 2 and result.action == "park" and result.notified
        assert result.linear_writes == ("comment", "state")
        [row] = harness.db.escalations(TICKET)
        assert (row["question"], row["kind"], row["status"], row["notified"]) == (QUESTION, "env_blocker", "open", 1)
        [(issue, body)] = harness.linear.comments
        assert issue == "linear-sample-1" and QUESTION in body and f"#{row['id']}" in body
        assert harness.linear.states == [("linear-sample-1", "Blocked")]
        assert len(harness.notices) == 1 and QUESTION in harness.notices[0]
        # A different question is new, and supersedes the older open one as before.
        harness.block("Which sample locale should the empty state use?")
        rows = harness.db.escalations(TICKET)
        assert [item["status"] for item in rows] == ["superseded", "open"]
        assert len(harness.linear.comments) == 2 and len(harness.notices) == 2
    finally:
        harness.close()


@pytest.mark.parametrize("closing", ["answered", "resolved", "superseded"])
def test_a_closed_question_asked_again_is_new(tmp_path, closing):
    harness = Harness(tmp_path / "harbor.db")
    try:
        harness.block(QUESTION)
        [row] = harness.db.escalations(TICKET)
        harness.db.update_escalation(row["id"], status=closing)
        again = harness.block(QUESTION)
        rows = harness.db.escalations(TICKET)
        assert len(rows) == 2 and rows[-1]["status"] == "open"
        assert again.escalation["id"] == rows[-1]["id"]
        assert len(harness.linear.comments) == 2 and len(harness.notices) == 2
    finally:
        harness.close()


def _evidence_sequence() -> list[str]:
    """53 blocked results over 18 distinct questions, shaped like the ledger.

    Four questions repeat 20, 6, 5 and 4 times; four more twice; ten once.
    Repeats vary in case and whitespace, as a model's re-asked question does.
    """

    counts = [1, 1, 1, 1, 20, 1, 6, 2, 1, 5, 2, 1, 4, 2, 1, 2, 1, 1]
    assert len(counts) == 18 and sum(counts) == 53
    sequence = []
    for index, count in enumerate(counts, start=1):
        text = f"Can SampleProject question {index} be unblocked with the sample setting?"
        for repeat in range(count):
            sequence.append(text if repeat % 2 == 0 else "  " + text.upper().replace(" ", "  \n") + " ")
    return sequence


def test_replay_of_the_evidence_ends_with_one_row_comment_and_notice_per_question(tmp_path):
    harness = Harness(tmp_path / "harbor.db")
    try:
        sequence = _evidence_sequence()
        for question in sequence:
            harness.block(question)
        rows = harness.db.escalations(TICKET)
        assert len(rows) == 18
        assert len({" ".join(row["question"].split()).casefold() for row in rows}) == 18
        assert len(harness.linear.comments) == 18
        assert len(harness.notices) == 18
        assert harness.resumed == []
        assert [row["status"] for row in rows] == ["superseded"] * 17 + ["open"]
    finally:
        harness.close()


def test_an_existing_ledger_upgrades_in_place(tmp_path):
    path = tmp_path / "harbor.db"
    db = HarborDB(path)
    legacy = db.record_escalation(TICKET, "run-1", "env_blocker", QUESTION, 2, status="open")
    db.record_escalation("SAMPLE-9", "run-9", "env_blocker", "An unrelated question?", 2, status="answered")
    db.close()
    # A ledger written before this change has no park receipts table.
    connection = sqlite3.connect(path)
    connection.execute("DROP TABLE IF EXISTS escalation_parks")
    connection.commit()
    before = connection.execute("SELECT * FROM escalations ORDER BY id").fetchall()
    connection.close()

    harness = Harness(path)
    try:
        connection = harness.db.connection
        assert [tuple(row) for row in connection.execute("SELECT * FROM escalations ORDER BY id")] == [
            tuple(row) for row in before
        ]
        # The legacy open row still suppresses a repeat of its question.
        again = harness.block(QUESTION)
        assert again.escalation["id"] == legacy["id"]
        assert len(harness.db.escalations(TICKET)) == 1
        assert harness.linear.comments == [] and harness.notices == []
    finally:
        harness.close()


# --- Resume only when something changed (First Mate recovery) --------------

BLOCKED = {
    "status": "blocked", "outcome": "no_pr", "waiting_on": "human", "summary": "sample tool denied",
    "blocker": {"kind": "env_blocker", "question": "Can the sample tool be allowed for this worktree?"},
}
RESUME = {"action": "resume", "instruction": "Retry the sample tool with the documented flag.", "reason": "transient"}


def _parked(tmp_path):
    """A blocked run whose question the real ladder escalated (open)."""

    db = ledger(tmp_path, final=BLOCKED, ticket=TICKET)
    supervisor, mate, linear = supervisor_for(tmp_path, db, RESUME)
    ladder = UnblockLadder(db, linear=linear, notifier=lambda text: None)
    ladder.workflow = supervisor.dispatcher.workflow
    result = run(ladder.handle({"identifier": TICKET, "id": "lin-86", "state": "Blocked"},
                               {"id": f"run-{TICKET}"}, BLOCKED))
    assert result.action == "park" and result.escalation["status"] == "open"
    resumed: list[tuple[str, str]] = []

    async def resume_session(run_id, prompt, *, before_launch=None):
        if before_launch is not None:
            before_launch()
        resumed.append((run_id, prompt))
        return True

    supervisor.resume_session = resume_session
    return db, supervisor, mate, resumed, result.escalation


def _age_checks(db):
    db.connection.execute("UPDATE first_mate_recoveries SET at = at - 3600")
    db.connection.commit()


def test_open_question_is_not_resumed_on_a_timer(tmp_path):
    db, supervisor, mate, resumed, escalation = _parked(tmp_path)
    try:
        monitor(supervisor)
        assert resumed == []
        [(action, reason)] = db.connection.execute("SELECT action, reason FROM first_mate_recoveries").fetchall()
        assert action == "wait" and f"#{escalation['id']}" in reason
        for _ in range(3):
            _age_checks(db)
            monitor(supervisor)
        assert resumed == []
        assert db.escalations(TICKET)[0]["status"] == "open"
    finally:
        db.close()


def _insert_pr(db, head):
    db.connection.execute(
        "INSERT OR REPLACE INTO prs(url, number, ticket, head_sha) VALUES (?,?,?,?)",
        ("https://github.com/owner/sample/pull/7", 7, TICKET, head),
    )
    db.connection.commit()


@pytest.mark.parametrize("change", ["answer", "workflow", "pr_head"])
def test_open_question_is_resumed_once_something_changed(tmp_path, change):
    db, supervisor, mate, resumed, escalation = _parked(tmp_path)
    try:
        if change == "answer":
            db.update_escalation(escalation["id"], status="answered")
        elif change == "workflow":
            supervisor.dispatcher.workflow = dataclasses.replace(supervisor.dispatcher.workflow, digest="0" * 64)
        else:
            _insert_pr(db, "a" * 40)
        monitor(supervisor)
        assert resumed == [(f"run-{TICKET}", RESUME["instruction"])]
    finally:
        db.close()


def test_pr_head_recorded_at_park_is_not_a_change(tmp_path):
    db = ledger(tmp_path, final=BLOCKED, ticket=TICKET)
    _insert_pr(db, "b" * 40)
    supervisor, mate, linear = supervisor_for(tmp_path, db, RESUME)
    ladder = UnblockLadder(db, linear=linear, notifier=lambda text: None)
    ladder.workflow = supervisor.dispatcher.workflow
    run(ladder.handle({"identifier": TICKET, "id": "lin-86", "state": "Blocked"}, {"id": f"run-{TICKET}"}, BLOCKED))
    resumed = []

    async def resume_session(run_id, prompt, *, before_launch=None):
        resumed.append(run_id)
        return True

    supervisor.resume_session = resume_session
    try:
        monitor(supervisor)
        assert resumed == []
        _insert_pr(db, "c" * 40)
        db.connection.execute("UPDATE runs SET final_json=?", (json.dumps({**BLOCKED, "summary": "pushed"}),))
        db.connection.commit()
        _age_checks(db)
        monitor(supervisor)
        assert resumed == [f"run-{TICKET}"]
    finally:
        db.close()


# --- First Mate is not called when nothing about the run changed ------------

WAIT = {"action": "wait", "reason": "waiting on the sample service", "instruction": ""}


def test_first_mate_is_not_invoked_again_for_an_unchanged_run(tmp_path):
    db = ledger(tmp_path, final=BLOCKED, ticket=TICKET)
    supervisor, mate, _ = supervisor_for(tmp_path, db, WAIT)
    try:
        monitor(supervisor)
        assert len(mate.prompts) == 1
        rows = db.connection.execute("SELECT COUNT(*) FROM first_mate_recoveries").fetchone()[0]
        for _ in range(3):
            _age_checks(db)
            monitor(supervisor)
        assert len(mate.prompts) == 1
        assert db.connection.execute("SELECT COUNT(*) FROM first_mate_recoveries").fetchone()[0] == rows

        # A new final result is a change.
        db.connection.execute("UPDATE runs SET final_json=?", (json.dumps({**BLOCKED, "summary": "tried again"}),))
        db.connection.commit()
        _age_checks(db)
        monitor(supervisor)
        assert len(mate.prompts) == 2

        # A new PR head is a change.
        _age_checks(db)
        _insert_pr(db, "d" * 40)
        monitor(supervisor)
        assert len(mate.prompts) == 3

        # A new run status is a change.
        _age_checks(db)
        db.connection.execute("UPDATE runs SET status='failed', terminal_reason='unexpected_exit'")
        db.connection.commit()
        monitor(supervisor)
        assert len(mate.prompts) == 4
    finally:
        db.close()


def test_a_failed_model_call_is_not_a_check(tmp_path):
    from harbor.first_mate import FirstMateError

    db = ledger(tmp_path, final=BLOCKED, ticket=TICKET)
    supervisor, mate, _ = supervisor_for(tmp_path, db, WAIT)
    calls = []

    async def failing(prompt):
        calls.append(prompt)
        raise FirstMateError("sample outage")

    mate.triage = failing
    try:
        monitor(supervisor)
        _age_checks(db)
        monitor(supervisor)
        assert len(calls) == 2  # an unavailable model never counts as having looked
    finally:
        db.close()


def test_a_watchdog_flag_is_always_shown_to_first_mate(tmp_path):
    from test_first_mate_recovery import flag

    db = ledger(tmp_path, final=BLOCKED, ticket=TICKET)
    supervisor, mate, _ = supervisor_for(tmp_path, db, WAIT)
    try:
        monitor(supervisor)
        flag(db, TICKET)
        monitor(supervisor)
        assert len(mate.prompts) == 2
    finally:
        db.close()


def test_find_cases_skips_only_a_run_checked_in_the_same_state(tmp_path):
    db = ledger(tmp_path, final=BLOCKED, ticket=TICKET)
    try:
        [case] = recovery.find_cases(db.connection, "Demo", {"recheck_minutes": 10})
        assert case.fingerprint
        recovery.mark_checked(db.connection, case)
        later = time.time() + 3600
        assert recovery.find_cases(db.connection, "Demo", {"recheck_minutes": 10}, now=later) == []
        db.connection.execute("UPDATE runs SET final_json=?", (json.dumps({**BLOCKED, "summary": "new"}),))
        db.connection.commit()
        assert len(recovery.find_cases(db.connection, "Demo", {"recheck_minutes": 10}, now=later)) == 1
    finally:
        db.close()


@pytest.mark.parametrize("change", ["answer", "workflow", "pr_head"])
def test_parked_run_already_checked_by_first_mate_resumes_once_something_changed(tmp_path, change):
    # Production order: First Mate looks first and is held as wait; the change
    # comes later; the next pass must see it and resume.
    db, supervisor, mate, resumed, escalation = _parked(tmp_path)
    try:
        monitor(supervisor)
        assert resumed == [] and len(mate.prompts) == 1
        _age_checks(db)
        monitor(supervisor)
        assert resumed == [] and len(mate.prompts) == 1  # nothing changed: no model call

        if change == "answer":
            db.update_escalation(escalation["id"], status="answered")
        elif change == "workflow":
            supervisor.dispatcher.workflow = dataclasses.replace(supervisor.dispatcher.workflow, digest="0" * 64)
        else:
            _insert_pr(db, "e" * 40)
        _age_checks(db)
        monitor(supervisor)
        assert len(mate.prompts) == 2
        assert resumed == [(f"run-{TICKET}", RESUME["instruction"])]
    finally:
        db.close()

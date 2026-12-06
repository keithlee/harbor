"""``harbor linear comment`` receipts its own comment so Harbor never wakes a builder for it.

Each test posts through the real CLI entry (``harbor.cli.main``) with a fake
Linear transport, then asks the real ``WakeDecider`` what the next poll does.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import harbor.cli as cli
from harbor.db import HarborDB
from harbor.wake import WakeDecider, apply_phase3_migration

KEY = "lin_api_sample_key_never_printed"
IDENTIFIER = "SAMPLE-42"
ISSUE_ID = "linear-uuid-sample-42"  # what the poller stores as the ticket's Linear id


class FakeLinear:
    """Answers ``commentCreate`` the way Linear does: the created comment, with its id."""

    posted: list[dict[str, Any]] = []

    def __init__(self, *, endpoint: str) -> None:
        self.token = KEY

    async def create_comment(self, issue: str, body: str) -> dict[str, Any]:
        comment = {"id": f"comment-{len(self.posted) + 1}", "body": body,
                   "createdAt": "2026-09-05T05:30:00Z", "updatedAt": "2026-09-05T05:30:00Z"}
        self.posted.append({"issue": issue, **comment})
        return {"success": True, "comment": {key: comment[key] for key in ("id", "body", "createdAt")}}

    async def close(self) -> None:
        return None


@pytest.fixture
def linear(monkeypatch) -> type[FakeLinear]:
    FakeLinear.posted = []
    monkeypatch.setattr(cli, "LinearClient", FakeLinear)
    return FakeLinear


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch) -> HarborDB:
    """A supervised ticket whose builder has parked, as Harbor's ledger records it."""

    path = tmp_path / "harbor.db"
    monkeypatch.setenv("HARBOR_DB_PATH", str(path))
    db = HarborDB(path)
    db.replace_tickets("SampleProject", [{
        "identifier": IDENTIFIER, "id": ISSUE_ID, "title": "A ticket", "state": "In Review",
        "blocked_by": [], "pr_urls": [], "owned": True, "hold": False,
    }])
    apply_phase3_migration(db)
    db.connection.execute(
        "INSERT INTO runs(id, ticket, role, status, waiting_on, started_at) "
        "VALUES ('run-42', ?, 'builder', 'waiting', 'human', '2026-09-05T05:00:00Z')",
        (IDENTIFIER,),
    )
    db.connection.commit()
    yield db
    db.close()


def polled(comments: list[dict[str, Any]]) -> dict[str, Any]:
    """The ticket as the next Linear poll hands it to the wake decider."""

    return {"identifier": IDENTIFIER, "id": ISSUE_ID, "title": "A ticket", "state": "In Review",
            "blocked_by": [], "pr_urls": [], "owned": True, "hold": False, "linear_comments": comments}


def as_observed(posted: dict[str, Any]) -> dict[str, Any]:
    return {"id": posted["id"], "body": posted["body"], "createdAt": posted["createdAt"],
            "updatedAt": posted["updatedAt"], "user": {"id": "user-operator", "name": "operator"}}


@pytest.mark.parametrize("given", [IDENTIFIER, IDENTIFIER.lower(), ISSUE_ID])
def test_builder_reply_is_not_a_wake_but_a_human_comment_still_is(ledger, linear, capsys, given) -> None:
    assert cli.main(["linear", "comment", given, "--body", "Fixed in abc1234."]) == 0
    out, err = capsys.readouterr()
    assert f"Harbor: commented on {given}" in out and err == ""
    [reply] = linear.posted

    # The builder's own reply: the next poll must not re-engage the builder for it.
    assert WakeDecider(ledger).decide(polled([as_observed(reply)]), {}) is None

    # A person's comment on the same ticket still re-engages the same builder session.
    human = {"id": "human-comment", "body": "Please also update the docs.",
             "createdAt": "2026-09-05T05:31:00Z", "updatedAt": "2026-09-05T05:31:00Z",
             "user": {"id": "user-owner", "name": "owner"}}
    wake = WakeDecider(ledger).decide(polled([as_observed(reply), human]), {})
    assert wake is not None and wake.action == "reengage" and wake.resume == "run-42"
    assert wake.facts["linear_comment"]["id"] == "human-comment"
    assert KEY not in out + err


def test_repeated_identical_replies_are_each_receipted(ledger, linear, capsys) -> None:
    for _ in range(2):
        assert cli.main(["linear", "comment", IDENTIFIER, "--body", "Done."]) == 0
    assert capsys.readouterr().err == ""
    assert WakeDecider(ledger).decide(polled([as_observed(c) for c in linear.posted]), {}) is None


def _notice_only(err: str) -> str:
    lines = err.splitlines()
    assert len(lines) == 1, err
    assert "Traceback" not in err and KEY not in err
    assert lines[0].startswith("Harbor: receipt not recorded in the Harbor ledger")
    return lines[0]


def test_unreadable_ledger_still_posts_the_comment_and_exits_zero(tmp_path, monkeypatch, linear, capsys) -> None:
    broken = tmp_path / "harbor.db"
    broken.write_bytes(b"this is not an SQLite database" * 100)
    monkeypatch.setenv("HARBOR_DB_PATH", str(broken))

    assert cli.main(["linear", "comment", IDENTIFIER, "--body", "Fixed."]) == 0

    out, err = capsys.readouterr()
    assert [c["body"] for c in linear.posted] == ["Fixed."]
    assert f"Harbor: commented on {IDENTIFIER}" in out and KEY not in out
    assert "could not be opened or written" in _notice_only(err)


def test_missing_ledger_still_posts_and_is_not_created(tmp_path, monkeypatch, linear, capsys) -> None:
    missing = tmp_path / "nowhere" / "harbor.db"
    monkeypatch.setenv("HARBOR_DB_PATH", str(missing))

    assert cli.main(["linear", "comment", IDENTIFIER, "--body", "Fixed."]) == 0

    out, err = capsys.readouterr()
    assert len(linear.posted) == 1 and f"Harbor: commented on {IDENTIFIER}" in out
    assert "no Harbor ledger" in _notice_only(err)
    assert not missing.parent.exists()


def test_response_without_a_comment_id_still_posts(ledger, monkeypatch, capsys) -> None:
    class NoIdLinear(FakeLinear):
        async def create_comment(self, issue: str, body: str) -> dict[str, Any]:
            return {"success": True}

    monkeypatch.setattr(cli, "LinearClient", NoIdLinear)
    assert cli.main(["linear", "comment", IDENTIFIER, "--body", "Fixed."]) == 0
    assert "no comment id" in _notice_only(capsys.readouterr().err)

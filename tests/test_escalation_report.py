"""``harbor escalations report``: recorded escalations by kind, outcome and waiting time."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from harbor import escalation_report as report
from harbor.db import HarborDB

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)


def at(**ago) -> str:
    return (NOW - timedelta(**ago)).isoformat(timespec="seconds")


class Ledger:
    """A real ledger with explicit timestamps."""

    def __init__(self, path):
        self.db = HarborDB(path)
        self.connection = self.db.connection

    def ticket(self, identifier: str, project: str = "SampleProject") -> None:
        self.connection.execute(
            "INSERT INTO tickets(identifier, project, title, state, observed_at) VALUES (?, ?, 'Sample', 'In Progress', ?)",
            (identifier, project, at()),
        )
        self.connection.commit()

    def ask(self, ticket: str, kind: str, question: str, rung: int = 2, *, asked: str, **extra) -> int:
        row = self.db.record_escalation(ticket, f"run-{ticket}", kind, question, rung, **extra)
        self.connection.execute("UPDATE escalations SET created_at = ? WHERE id = ?", (asked, row["id"]))
        self.connection.commit()
        return int(row["id"])

    def answer(self, escalation: int, *, answered: str) -> None:
        self.db.update_escalation(escalation, status="answered")
        self.connection.execute("UPDATE escalations SET answered_at = ? WHERE id = ?", (answered, escalation))
        self.connection.commit()

    def collect(self, **kwargs) -> dict:
        return report.collect(self.connection, now=NOW, **kwargs)


@pytest.fixture
def ledger(tmp_path):
    value = Ledger(tmp_path / "harbor.db")
    yield value
    value.db.close()


def populated(ledger: Ledger) -> None:
    for name in ("SAMPLE-1", "SAMPLE-2", "SAMPLE-3", "SAMPLE-4"):
        ledger.ticket(name)
    ledger.ticket("OTHER-1", project="OtherProject")
    # SAMPLE-1: the same set-up question asked three times; the last copy is still open.
    for hours in (30, 29, 28):
        ledger.ask("SAMPLE-1", "env_blocker", "May the builder run the harbor CLI?", asked=at(hours=hours))
    # SAMPLE-2: a decision a human answered four hours after the page.
    decision = ledger.ask("SAMPLE-2", "product_decision", "Should the export include drafts?", asked=at(hours=10))
    ledger.answer(decision, answered=at(hours=6))
    # SAMPLE-3: Harbor cited a source itself (rung 1), then a conflict a human answered in 30 minutes.
    ledger.ask("SAMPLE-3", "ambiguous_ac", "Which date format?", 1, asked=at(hours=5), citation="README.md:3",
               answer="ISO dates")
    conflict = ledger.ask("SAMPLE-3", "conflicting_instruction", "The ticket and the skill disagree.", asked=at(hours=4))
    ledger.answer(conflict, answered=at(hours=3, minutes=30))
    # SAMPLE-4: a proof question replaced by a different one, which is then closed with no answer.
    ledger.ask("SAMPLE-4", "missing_proof_capability", "No simulator is booted.", asked=at(hours=3))
    ledger.ask("SAMPLE-4", "github_transport", "The GitHub helper cannot push.", asked=at(hours=2))
    ledger.db.close_open_escalations("SAMPLE-4")
    # Another project's question never appears in SampleProject's report.
    ledger.ask("OTHER-1", "env_blocker", "May the builder use the network?", asked=at(hours=1))


def test_rows_are_grouped_into_distinct_questions_and_outcomes(ledger):
    populated(ledger)
    result = ledger.collect(project="SampleProject")

    assert (result["rows"], result["questions"]) == (8, 6)
    assert result["reached_human"] == 5 and result["settled_without_human"] == 1
    assert result["reached_human_by_category"] == {"decision": 1, "set-up": 3, "conflict": 1, "other": 0}
    assert result["outcomes"] == {
        "answered": 2, "auto_accepted": 0, "settled_by_harbor": 1, "harbor_pending": 0,
        "superseded": 1, "closed": 1, "waiting": 1,
    }
    by_kind = {entry["kind"]: entry for entry in result["by_kind"]}
    assert (by_kind["env_blocker"]["rows"], by_kind["env_blocker"]["questions"]) == (3, 1)
    assert by_kind["env_blocker"]["waiting"] == 1 and by_kind["env_blocker"]["category"] == "set-up"
    assert by_kind["ambiguous_ac"]["reached_human"] == 0 and by_kind["ambiguous_ac"]["settled_by_harbor"] == 1
    assert by_kind["missing_proof_capability"]["superseded"] == 1 and by_kind["github_transport"]["closed"] == 1


def test_waiting_time_is_measured_from_the_first_page(ledger):
    populated(ledger)
    result = ledger.collect(project="SampleProject")

    # Answered: 4h and 30m after their pages; the median of two is their mean.
    assert result["answer_wait_seconds"] == {"median": 8100.0, "longest": 14400.0, "answers": 2}
    # Still open: asked three times, so it has waited since the first page, not the last copy.
    [waiting] = result["waiting"]
    assert waiting["ticket"] == "SAMPLE-1" and waiting["rows"] == 3
    assert waiting["waiting_seconds"] == 30 * 3600


def test_a_question_asked_again_after_its_answer_waits_from_the_new_page(ledger):
    ledger.ticket("SAMPLE-1")
    first = ledger.ask("SAMPLE-1", "env_blocker", "May the builder run adb?", asked=at(hours=20))
    ledger.answer(first, answered=at(hours=19))
    ledger.ask("SAMPLE-1", "env_blocker", "May the builder run adb?", asked=at(hours=2))

    result = ledger.collect()
    assert result["outcomes"]["waiting"] == 1 and result["outcomes"]["answered"] == 0
    assert result["waiting"][0]["waiting_seconds"] == 2 * 3600


def test_an_auto_accepted_answer_is_not_counted_as_a_human_answer(ledger):
    from harbor import auto_accept

    ledger.ticket("SAMPLE-1")
    ledger.ticket("SAMPLE-2")
    delivered = ledger.ask("SAMPLE-1", "product_decision", "Which copy?", asked=at(hours=3))
    handed_back = ledger.ask("SAMPLE-2", "product_decision", "Which colour?", asked=at(hours=3))
    auto_accept.initialize(ledger.connection)
    for escalation, ticket, flag in ((delivered, "SAMPLE-1", 1), (handed_back, "SAMPLE-2", 0)):
        ledger.connection.execute(
            "INSERT INTO auto_accepts(escalation_id, ticket, run_id, source, kind, question, option, recommendation, "
            "method, at, delivered) VALUES (?, ?, 'run', 'ladder', 'product_decision', 'q', 'o', 'r', 'm', ?, ?)",
            (escalation, ticket, at(hours=2), flag),
        )
    ledger.answer(delivered, answered=at(hours=2))
    # Option 1 never reached SAMPLE-2's builder, and a human answered afterwards.
    ledger.answer(handed_back, answered=at(hours=1))

    result = ledger.collect()
    assert result["outcomes"]["auto_accepted"] == 1 and result["outcomes"]["answered"] == 1
    assert result["answer_wait_seconds"] == {"median": 7200.0, "longest": 7200.0, "answers": 1}
    # The ladder records a rung-2 row and auto-accepts it in the same call without paging anyone, so
    # only the question that was handed back reached a human.
    assert result["reached_human"] == 1 and result["settled_without_human"] == 1
    assert result["reached_human_by_category"]["decision"] == 1


def test_the_real_ladders_auto_accept_reaches_nobody(tmp_path):
    """Drive the real unblock ladder: a low-risk first option is accepted with no page and no notification."""

    from test_auto_accept_first_option import Harness, blocker

    harness = Harness(tmp_path)
    try:
        harness.block(blocker("Option 1"))
        result = report.collect(harness.db.connection, now=datetime.now(timezone.utc))
    finally:
        harness.db.close()
    assert result["questions"] == 1 and result["outcomes"]["auto_accepted"] == 1
    assert result["reached_human"] == 0 and result["settled_without_human"] == 1


def _token_page(tmp_path, monkeypatch):
    """The real ladder's GitHub-token page, with a notifier that fails (as it does where there is no desktop)."""

    from harbor.unblock import UnblockLadder
    from test_unblock_phase7 import _github_profile, run, ticket

    monkeypatch.delenv("SAMPLE_GITHUB_TOKEN", raising=False)
    db = HarborDB(tmp_path / "harbor.db")

    async def notify(message):
        raise FileNotFoundError("osascript")

    result = run(UnblockLadder(db, notifier=notify, remediation_executor=lambda command: None,
                               github_profile=_github_profile()).handle(
        ticket(), {"id": "builder-session"},
        {"blocker": {"kind": "github_transport", "question": "GitHub token missing"}}))
    assert result.action == "escalate"
    [page] = db.open_escalations()
    assert (page["rung_resolved"], page["notified"]) == (0, 0)   # a page below rung 2 that nobody was notified of
    return db, page


def test_a_token_page_that_was_never_notified_still_reached_a_human_after_it_is_closed(tmp_path, monkeypatch):
    db, page = _token_page(tmp_path, monkeypatch)
    try:
        assert report.collect(db.connection, now=NOW)["outcomes"]["waiting"] == 1
        db.close_open_escalations(page["ticket"], status="resolved", run_id=page["run_id"])   # a verified merge
        result = report.collect(db.connection, now=NOW)
    finally:
        db.close()
    assert result["reached_human"] == 1 and result["settled_without_human"] == 0
    assert result["outcomes"]["closed"] == 1 and result["outcomes"]["settled_by_harbor"] == 0


def test_a_token_page_that_was_never_notified_still_reached_a_human_after_it_is_replaced(tmp_path, monkeypatch):
    db, page = _token_page(tmp_path, monkeypatch)
    try:
        db.record_escalation(page["ticket"], page["run_id"], "env_blocker", "May the builder run adb?", 2)
        result = report.collect(db.connection, now=NOW)
    finally:
        db.close()
    assert result["reached_human"] == 2
    assert result["outcomes"]["superseded"] == 1 and result["outcomes"]["waiting"] == 1


def test_an_operator_answer_that_overrides_an_auto_accept_is_a_human_answer(tmp_path):
    """``harbor answer`` accepts an already answered escalation and links a resolution to it."""

    from test_auto_accept_first_option import Harness, blocker

    harness = Harness(tmp_path)
    try:
        harness.block(blocker("Option 1"))
        [row] = harness.db.escalations()
        assert report.collect(harness.db.connection)["outcomes"]["auto_accepted"] == 1
        resolution = harness.db.record_resolution(row["kind"], row["question"], "No: write the longer paragraph",
                                                  f"operator:escalation-{row['id']}", source_ticket=row["ticket"],
                                                  replace=True)
        harness.db.update_escalation(row["id"], status="answered", resolution_id=resolution["id"])
        result = report.collect(harness.db.connection)
    finally:
        harness.db.close()
    assert result["outcomes"]["answered"] == 1 and result["outcomes"]["auto_accepted"] == 0
    assert result["reached_human"] == 1 and result["answer_wait_seconds"]["answers"] == 1


def test_a_page_first_mate_later_auto_accepted_still_reached_a_human(ledger):
    """First Mate answers a question that was already parked for a human; only the ladder's own
    auto-accept happens before anyone is paged."""

    from harbor import auto_accept

    ledger.ticket("SAMPLE-1")
    page = ledger.ask("SAMPLE-1", "product_decision", "Which copy?", asked=at(hours=3))   # not notified
    auto_accept.initialize(ledger.connection)
    ledger.connection.execute(
        "INSERT INTO auto_accepts(escalation_id, ticket, run_id, source, kind, question, option, recommendation, "
        "method, at, delivered) VALUES (?, 'SAMPLE-1', 'run', 'first_mate', 'product_decision', 'q', 'o', 'r', 'm', ?, 1)",
        (page, at(hours=2)),
    )
    ledger.answer(page, answered=at(hours=2))

    result = ledger.collect()
    assert result["outcomes"]["auto_accepted"] == 1 and result["outcomes"]["answered"] == 0
    assert result["reached_human"] == 1


def test_the_outcome_is_how_the_latest_ask_ended_not_an_earlier_answer(ledger):
    ledger.ticket("SAMPLE-1")
    first = ledger.ask("SAMPLE-1", "env_blocker", "May the builder run adb?", asked=at(hours=20))
    ledger.answer(first, answered=at(hours=19))
    ledger.ask("SAMPLE-1", "env_blocker", "May the builder run adb?", asked=at(hours=5))       # asked again
    ledger.ask("SAMPLE-1", "env_blocker", "May the builder write /tmp?", asked=at(hours=1))    # then replaced

    result = ledger.collect()
    assert result["outcomes"]["answered"] == 0 and result["outcomes"]["superseded"] == 1
    assert result["outcomes"]["waiting"] == 1 and result["answer_wait_seconds"]["answers"] == 0
    assert result["reached_human"] == 2


def test_a_pending_harbor_fix_and_one_replaced_before_it_finished(ledger):
    ledger.ticket("SAMPLE-1")
    ledger.ticket("SAMPLE-2")
    ledger.ask("SAMPLE-1", "github_transport", "The push failed.", 0, asked=at(hours=2), status="resume_pending")
    ledger.ask("SAMPLE-2", "github_transport", "The fetch failed.", 0, asked=at(hours=2), status="resume_pending")
    ledger.ask("SAMPLE-2", "env_blocker", "May the builder write /tmp?", asked=at(hours=1))

    result = ledger.collect()
    assert result["reached_human"] == 1 and result["settled_without_human"] == 2
    assert (result["outcomes"]["harbor_pending"], result["outcomes"]["superseded"], result["outcomes"]["waiting"]) == (1, 1, 1)
    assert result["outcomes"]["settled_by_harbor"] == 0  # a fix that never finished is not counted as settled


def test_an_unreadable_timestamp_gives_an_unknown_wait(ledger):
    ledger.ticket("SAMPLE-1")
    ledger.ask("SAMPLE-1", "env_blocker", "May the builder run adb?", asked="not a time")

    result = ledger.collect()
    assert result["waiting"][0]["waiting_seconds"] is None
    assert "waiting unknown" in report.format_report(result)


def test_an_operator_page_recorded_below_rung_two_reaches_a_human(ledger):
    """The ladder's GitHub-token path records rung 0 with status open and notifies the operator."""

    ledger.ticket("SAMPLE-1")
    ledger.ticket("SAMPLE-2")
    page = ledger.ask("SAMPLE-1", "github_transport", "The builder cannot reach GitHub.", 0, asked=at(hours=6),
                      status="open", answer="export the project's GitHub token; then retry this builder session.")
    ledger.connection.execute("UPDATE escalations SET notified = 1 WHERE id = ?", (page,))
    # A Harbor fix that completed without paging anyone stays settled by Harbor.
    ledger.ask("SAMPLE-2", "github_transport", "The push was rejected.", 0, asked=at(hours=5), answer="re-pushed")

    result = ledger.collect()
    assert result["reached_human"] == 1 and result["settled_without_human"] == 1
    assert result["outcomes"]["waiting"] == 1 and result["outcomes"]["settled_by_harbor"] == 1
    [waiting] = result["waiting"]
    assert (waiting["escalation"], waiting["ticket"], waiting["waiting_seconds"]) == (page, "SAMPLE-1", 6 * 3600)
    assert f"#{page} SAMPLE-1 github_transport (set-up) · waiting 6h" in report.format_report(result)

    ledger.answer(page, answered=at(hours=4))
    result = ledger.collect()
    assert result["outcomes"]["answered"] == 1 and result["outcomes"]["waiting"] == 0
    assert result["outcomes"]["settled_by_harbor"] == 1 and result["reached_human"] == 1
    assert result["answer_wait_seconds"] == {"median": 7200.0, "longest": 7200.0, "answers": 1}


def test_a_notified_page_below_rung_two_still_counts_after_it_is_replaced(ledger):
    ledger.ticket("SAMPLE-1")
    page = ledger.ask("SAMPLE-1", "github_transport", "The builder cannot reach GitHub.", 0, asked=at(hours=6),
                      status="open")
    ledger.connection.execute("UPDATE escalations SET notified = 1 WHERE id = ?", (page,))
    ledger.ask("SAMPLE-1", "env_blocker", "May the builder run adb?", asked=at(hours=1))   # supersedes the page

    result = ledger.collect()
    assert result["reached_human"] == 2 and result["outcomes"]["superseded"] == 1 and result["outcomes"]["waiting"] == 1


def test_since_and_project_filters(ledger):
    populated(ledger)

    assert ledger.collect()["questions"] == 7                       # every project
    assert ledger.collect(project="sampleproject")["questions"] == 6  # the project name is not case sensitive
    assert ledger.collect(project="OtherProject")["questions"] == 1
    assert ledger.collect(project="NoSuchProject")["questions"] == 0
    recent = ledger.collect(project="SampleProject", since=at(hours=4, minutes=30))
    assert recent["questions"] == 3 and recent["rows"] == 3


def test_a_ledger_without_the_newer_tables_or_columns_still_reports(tmp_path):
    connection = sqlite3.connect(tmp_path / "old.db")
    assert report.collect(connection, now=NOW)["questions"] == 0  # no escalations table at all
    connection.execute(
        "CREATE TABLE escalations (id INTEGER PRIMARY KEY, ticket TEXT, run_id TEXT, kind TEXT NOT NULL, "
        "question TEXT NOT NULL, rung_resolved INTEGER NOT NULL, created_at TEXT NOT NULL)"
    )
    connection.executemany(
        "INSERT INTO escalations(ticket, kind, question, rung_resolved, created_at) VALUES (?, ?, ?, ?, ?)",
        [("SAMPLE-1", "env_blocker", "Paged?", 2, at(hours=2)), ("SAMPLE-1", "env_blocker", "Settled?", 1, at(hours=1))],
    )
    result = report.collect(connection, now=NOW)
    # A legacy row has no status: rung 2 was a page that is still open, rung 0/1 was settled.
    assert result["outcomes"]["waiting"] == 1 and result["outcomes"]["settled_by_harbor"] == 1
    assert report.collect(connection, project="SampleProject", now=NOW)["questions"] == 0  # no tickets table
    connection.close()


@pytest.mark.parametrize("seconds, text", [
    (None, "unknown"), (20, "under a minute"), (12 * 60, "12m"), (3 * 3600, "3h"), (3 * 3600 + 20 * 60, "3h 20m"),
    (2 * 86400, "2d"), (2 * 86400 + 4 * 3600 + 59, "2d 4h"),
])
def test_duration(seconds, text):
    assert report.duration(seconds) == text


def test_category_normalises_the_kind():
    assert report.category("Product-Decision") == "decision"
    assert report.category("env blocker") == "set-up"
    assert report.category("conflicting_instruction") == "conflict"
    assert report.category("") == "other" and report.category(None) == "other"


def test_text_report(ledger):
    populated(ledger)
    text = report.format_report(ledger.collect(project="SampleProject"))

    assert "Escalations (SampleProject): 8 recorded for 6 distinct questions" in text
    assert "Reached a human: 5 of 6 questions" in text
    assert "  set-up      3   access, environment, proof capability or GitHub transport" in text
    assert "  Answered by a human: 2 (median wait 2h 15m, longest 4h)" in text
    assert "  Waiting on a human now: 1 (oldest 1d 6h)" in text
    assert "Kind                      Category  Rows  Questions  Reached a human  Answered  Waiting" in text
    assert "env_blocker               set-up       3          1                1         0        1" in text
    assert "waiting 1d 6h" in text and "May the builder run the harbor CLI?" in text
    assert text.endswith("The kind is the one the builder reported; Harbor does not verify it.")

    empty = report.format_report(ledger.collect(project="NoSuchProject", since=at(hours=1)))
    assert empty == f"No escalations recorded (NoSuchProject, since {at(hours=1)})."


def test_a_long_question_is_shortened_in_the_text_report(ledger):
    ledger.ticket("SAMPLE-1")
    ledger.ask("SAMPLE-1", "env_blocker", "word " * 100, asked=at(minutes=5))
    line = report.format_report(ledger.collect()).splitlines()[-3]
    assert line.endswith("…") and len(line.strip()) == report.QUESTION_PREVIEW


def test_cli_reads_the_ledger_read_only(tmp_path, monkeypatch, capsys):
    from harbor.cli import main

    path = tmp_path / "harbor.db"
    monkeypatch.setenv("HARBOR_DB_PATH", str(path))
    value = Ledger(path)
    try:
        populated(value)
    finally:
        value.db.close()
    before = path.read_bytes()

    assert main(["escalations", "report", "SampleProject", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["questions"] == 6 and data["project"] == "SampleProject"
    assert main(["escalations", "report", "--since", "100000d"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("Escalations (all projects, since ") and "9 recorded for 7 distinct questions" in out
    assert main(["escalations", "report", "--since", "yesterday"]) == 2
    assert "--since must be" in capsys.readouterr().err
    assert path.read_bytes() == before  # nothing was written


def test_cli_without_a_ledger_reports_nothing_and_creates_none(tmp_path, monkeypatch, capsys):
    from harbor.cli import main

    path = tmp_path / "missing" / "harbor.db"
    monkeypatch.setenv("HARBOR_DB_PATH", str(path))
    assert main(["escalations", "report"]) == 0
    assert capsys.readouterr().out.strip() == "No escalations recorded (all projects)."
    assert not path.exists() and not path.parent.exists()


def test_cli_reports_a_ledger_it_may_not_open(tmp_path, monkeypatch, capsys):
    import os
    from harbor.cli import main

    path = tmp_path / "harbor.db"
    value = Ledger(path)
    value.db.close()
    path.chmod(0)
    monkeypatch.setenv("HARBOR_DB_PATH", str(path))
    try:
        if os.access(path, os.R_OK):
            pytest.skip("this user can read a mode-000 file")
        assert main(["escalations", "report"]) == 2
        assert "cannot read the ledger" in capsys.readouterr().err
    finally:
        path.chmod(0o600)


def test_cli_reports_a_ledger_in_a_directory_it_may_not_enter(tmp_path, monkeypatch, capsys):
    import os
    from harbor.cli import main

    folder = tmp_path / "locked"
    folder.mkdir()
    value = Ledger(folder / "harbor.db")
    populated(value)
    value.db.close()
    monkeypatch.setenv("HARBOR_DB_PATH", str(folder / "harbor.db"))
    folder.chmod(0)
    try:
        if os.access(folder, os.X_OK):
            pytest.skip("this user can enter a mode-000 directory")
        assert main(["escalations", "report"]) == 2    # not "No escalations recorded"
        captured = capsys.readouterr()
        assert "cannot read the ledger" in captured.err and "No escalations" not in captured.out
    finally:
        folder.chmod(0o700)


def test_cli_reports_a_ledger_path_that_is_not_a_file(tmp_path, monkeypatch, capsys):
    from harbor.cli import main

    monkeypatch.setenv("HARBOR_DB_PATH", str(tmp_path))                     # a directory
    assert main(["escalations", "report"]) == 2
    assert "cannot read the ledger" in capsys.readouterr().err
    (tmp_path / "file").write_text("x")
    monkeypatch.setenv("HARBOR_DB_PATH", str(tmp_path / "file" / "harbor.db"))  # under a file, not a directory
    assert main(["escalations", "report"]) == 2
    assert "cannot read the ledger" in capsys.readouterr().err


def test_cli_rejects_a_since_value_too_large_to_be_a_date(tmp_path, monkeypatch, capsys):
    from harbor.cli import main

    monkeypatch.setenv("HARBOR_DB_PATH", str(tmp_path / "harbor.db"))
    assert main(["escalations", "report", "--since", "4000000d"]) == 2
    assert "--since" in capsys.readouterr().err


def test_cli_reports_an_unreadable_ledger(tmp_path, monkeypatch, capsys):
    from harbor.cli import main

    path = tmp_path / "harbor.db"
    path.write_bytes(b"not a sqlite database at all, just some bytes" * 40)
    monkeypatch.setenv("HARBOR_DB_PATH", str(path))
    assert main(["escalations", "report"]) == 2
    assert "cannot read the ledger" in capsys.readouterr().err

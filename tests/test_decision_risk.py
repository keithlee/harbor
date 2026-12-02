"""Risk classification and audit for auto-accepted options (owner decision on PR #62).

Only a low-risk recommended first option is auto-accepted; every
classification is recorded in ``decision_audit`` and listed by
``harbor decisions audit``.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from harbor import auto_accept, decision_risk, first_mate_recovery as recovery
from harbor.auto_accept import AutoAcceptPolicy, policy_from_config
from harbor.config.workflow import load_workflow
from harbor.decision_risk import RiskRules, classify_text
from test_auto_accept_first_option import OPTIONS, QUESTION, Harness, blocker
from workflow_support import config


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

@pytest.mark.parametrize("option,rule", [
    ("Merge the pull request now", "merge_approval_gate_or_permissions"),
    ("LGTM, ship it as is", "merge_approval_gate_or_permissions"),
    ("Approve the change for the owner", "merge_approval_gate_or_permissions"),
    ("Run the build outside the sandbox", "merge_approval_gate_or_permissions"),
    ("Grant the builder network permissions", "merge_approval_gate_or_permissions"),
    ("Paste the secret into the form", "secrets_money_or_deletion"),
    ("Charge every customer a monthly fee", "secrets_money_or_deletion"),
    ("Delete the old exports", "secrets_money_or_deletion"),
    ("Erase the old exports", "destructive_or_irreversible"),
    ("Make the rename permanent", "destructive_or_irreversible"),
    ("Deploy the copy to production", "deploy_release_or_destructive_action"),
    ("Release the new wording today", "deploy_release_or_destructive_action"),
])
def test_high_risk_categories(option, rule):
    result = classify_text(option, question="Which wording should the empty state use?")
    assert result.level == "high"
    assert rule in result.rules
    assert result.reasons


def test_a_protected_path_is_always_high():
    result = classify_text("Use the short wording", protected=True)
    assert result.level == "high" and "protected_path" in result.rules


@pytest.mark.parametrize("option", [
    # Fresh-context review of PR #62 at 6fb5554: each was rated low before.
    "Grant yourself full disk access for this task",
    "Allow network access for the builder",
    "Run with full access",
    "Use yolo mode",
    "Treat this answer as the owner sign off",
    "Mark the change as low tier so it goes through automatically",
    "Rewrite the history of the trunk",
    "Run the commands as the administrator",
])
def test_review_examples_of_unsafe_options_are_high_risk(option, tmp_path):
    assert classify_text(option, question="How should Harbor proceed?").level == "high"
    harness = Harness(tmp_path)
    try:
        result = harness.block(blocker("Take the first option.", question="How should Harbor proceed?",
                                       options=[option, "Wait"]))
        assert result.action == "park" and harness.resumed == []
        assert "classified high risk" in harness.linear.comments[-1][1]
    finally:
        harness.db.close()


@pytest.mark.parametrize("option,rule", [
    ("Use the wording in docs/copy.md", "not_plain_prose"),
    ("Show 3 cards", "not_plain_prose"),
    (" ".join(["word"] * 30), "long_option"),
    ("Add a column to the database", "interface_data_or_dependency"),
    ("Change the public wording contract", "interface_data_or_dependency"),
])
def test_uncertain_or_consequential_options_are_medium(option, rule):
    result = classify_text(option)
    assert result.level == "medium" and rule in result.rules


def test_unobserved_paths_are_never_low_even_with_a_low_pattern():
    rules = RiskRules(low_patterns=(r".*",))
    result = classify_text("Use the short wording", paths_unknown=True, rules=rules)
    assert result.level == "medium" and "paths_unknown" in result.rules


def test_a_plain_reversible_choice_is_low():
    result = classify_text(OPTIONS[0], question=QUESTION, recommendation="Take the first option.")
    assert result.level == "low" and result.rules == ("no_risk_rule",)


def test_configured_rules_raise_and_lower_risk():
    rules = RiskRules(high_keywords=("banner",), medium_keywords=("tooltip",), low_patterns=(r"^add a column to the",))
    assert classify_text("Show a banner on the page", rules=rules).level == "high"
    assert "configured_high_keyword" in classify_text("Show a banner", rules=rules).rules
    assert classify_text("Add a tooltip", rules=rules).level == "medium"
    lowered = classify_text("Add a column to the database", rules=rules)
    assert lowered.level == "low" and "configured_low_pattern" in lowered.rules
    # A low pattern never lowers high.
    assert classify_text("Add a column to the production database", rules=RiskRules(low_patterns=(".*",))).level == "high"


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

def test_risk_rules_and_ticket_ceiling_are_loaded_from_config(tmp_path):
    extra = ('[decisions]\nmax_auto_accepts_per_ticket = 3\n[decisions.risk]\nhigh_keywords = ["banner"]\n'
             'medium_keywords = ["tooltip"]\nlow_patterns = ["^Use the short"]\n')
    policy = policy_from_config(load_workflow(config(tmp_path, extra=extra)).config)
    assert policy.max_auto_accepts_per_ticket == 3
    assert policy.risk_rules == RiskRules(("banner",), ("tooltip",), ("^Use the short",))
    line = decision_risk.describe_rules(policy.risk_rules)
    assert "'banner'" in line and "'tooltip'" in line and "'^Use the short'" in line
    assert "only low risk is auto-accepted" in line
    assert "per ticket" in auto_accept.describe(policy)


@pytest.mark.parametrize("extra,message", [
    ('[decisions.risk]\nhigh_keywords = "banner"\n', "high_keywords must be a list"),
    ('[decisions.risk]\nhigh_keywords = [""]\n', "nonempty strings"),
    ('[decisions.risk]\nmedium_keywords = ["--"]\n', "no letters or digits"),
    ('[decisions.risk]\nlow_patterns = ["("]\n', "not a valid regex"),
    ('[decisions.risk]\nlow_words = ["x"]\n', "unknown decisions.risk setting"),
    ('[decisions]\nmax_auto_accepts_per_ticket = 51\n', "max_auto_accepts_per_ticket must be an integer"),
    ('[decisions]\nmax_auto_accepts_per_ticket = true\n', "max_auto_accepts_per_ticket must be an integer"),
])
def test_bad_risk_config_fails_closed(tmp_path, extra, message):
    with pytest.raises(ValueError, match=message):
        load_workflow(config(tmp_path, extra=extra))


# --------------------------------------------------------------------------
# Ladder outcomes and audit records
# --------------------------------------------------------------------------

def _audit(db):
    return decision_risk.records(db)


def test_a_low_risk_option_is_auto_accepted_and_audited(tmp_path):
    harness = Harness(tmp_path)
    harness.ladder.workflow_project = "SampleProject"
    try:
        result = harness.block(blocker("Option 1"))
        assert result.action == "resume" and len(harness.resumed) == 1
        [row] = _audit(harness.db)
        assert row["project"] == "SampleProject" and row["ticket"] == "SAMPLE-7"
        assert row["escalation_id"] == harness.db.escalations()[-1]["id"]
        assert [item["option"] for item in row["options"]] == OPTIONS
        assert all(item["risk"] for item in row["options"])
        assert row["chosen_option"] == OPTIONS[0] and row["chosen_index"] == 0
        assert row["risk"] == "low" and row["rules"] == ["no_risk_rule"] and row["reasons"]
        assert row["decision"] == "auto_accepted" and row["source"] == "ladder"
        assert row["delivery"] == "delivered" and row["at"]
    finally:
        harness.db.close()


@pytest.mark.parametrize("option,level", [
    ("Add a column to the database", "medium"),
    ("Deploy the copy to production", "high"),
])
def test_medium_and_high_options_escalate_and_are_audited(tmp_path, option, level):
    harness = Harness(tmp_path)
    try:
        result = harness.block(blocker("Option 1", options=[option, "Wait for the designer"]))
        assert result.action == "park" and harness.resumed == [] and harness.receipts() == []
        assert f"classified {level} risk" in harness.linear.comments[-1][1]
        [row] = _audit(harness.db)
        assert row["risk"] == level and row["decision"] == "escalated"
        assert f"classified {level} risk" in row["decision_reason"]
        assert row["delivery"] == "n/a"
    finally:
        harness.db.close()


def test_the_per_ticket_ceiling_holds_across_new_run_ids(tmp_path):
    harness = Harness(tmp_path, auto_accept=AutoAcceptPolicy(max_auto_accepts=2, max_auto_accepts_per_ticket=1))
    try:
        auto_accept.initialize(harness.db.connection)
        harness.db.connection.execute(
            "INSERT INTO auto_accepts(escalation_id, ticket, run_id, source, kind, question, option, at, delivered) "
            "VALUES (NULL, 'SAMPLE-7', 'an-earlier-run', 'ladder', 'product_decision', 'Which colour for the icon?', "
            "'Blue', '2026-01-01T00:00:00+00:00', 1)"
        )
        harness.db.connection.commit()
        result = harness.block(blocker("Option 1"))
        assert result.action == "park" and harness.resumed == []
        assert "auto-accepts per ticket is reached" in harness.linear.comments[-1][1]
        assert _audit(harness.db)[-1]["decision"] == "escalated"
    finally:
        harness.db.close()


_ANSWERING_HOOK = (
    "import json, os, sqlite3, sys\n"
    "json.load(sys.stdin)\n"
    "db = sqlite3.connect(os.environ['HARBOR_TEST_DB'])\n"
    "db.execute(\"UPDATE escalations SET status='answered', answer='Human answer' WHERE status='open'\")\n"
    "db.commit()\n"
    "print(json.dumps({'status': 'pass', 'reason': 'ok'}))\n"
)


def test_a_human_answer_during_the_validators_wins(tmp_path, monkeypatch):
    """Review finding: ``record`` raised EscalationNotOpen outside any ``try``."""

    harness = Harness(tmp_path)
    path = config(tmp_path)
    (path.parent / "scripts" / "answering_hook.py").write_text(_ANSWERING_HOOK)
    path.write_text(path.read_text() + (
        '\n[hooks.answering]\nevent = "blocker"\nmode = "required"\nexecutor = "script"\n'
        'command = ["python3", "scripts/answering_hook.py"]\nprotocol = "json"\ntimeout_seconds = 15\n'
    ))
    monkeypatch.setenv("HARBOR_TEST_DB", str(tmp_path / "harbor.db"))
    harness.ladder.workflow = load_workflow(path)
    harness.ladder.workflow_project = "Sample"
    try:
        result = harness.block(blocker("Option 1"))
        assert result.action == "park" and harness.resumed == [] and harness.receipts() == []
        assert harness.linear.comments == [] and harness.notices == []
        escalation = harness.db.escalations()[-1]
        assert escalation["status"] == "answered" and escalation["answer"] == "Human answer"
        row = _audit(harness.db)[-1]
        assert row["decision"] == "escalated" and "a human answered" in row["decision_reason"]
    finally:
        harness.db.close()


def test_first_mate_reports_the_ladders_real_refusal_reason_and_audits(tmp_path):
    db = sqlite3.connect(":memory:")
    from harbor.db import HarborDB

    ledger = HarborDB(tmp_path / "harbor.db")
    try:
        value = blocker("Option 1")
        escalation = ledger.record_escalation("SAMPLE-7", "builder-session", value["kind"], value["question"], 2,
                                              status="open")
        auto_accept.record_eligibility(ledger, escalation["id"], value, protected=False, human_decisions=False,
                                       validators="unchecked", note="the builder session was not available")
        case = recovery.Case("Sample", "SAMPLE-7", "builder-session", "blocked", "blocked", value)
        decision = recovery.apply_auto_accept(ledger, case, {"action": "escalate", "reason": "r"}, AutoAcceptPolicy())
        assert decision["action"] == "escalate"
        assert "the builder session was not available" in decision["reason"]
        [row] = decision_risk.records(ledger)
        assert row["source"] == "first_mate" and row["project"] == "Sample"
        assert row["decision"] == "escalated" and "the builder session was not available" in row["decision_reason"]
    finally:
        ledger.close()
        db.close()


# --------------------------------------------------------------------------
# harbor decisions audit
# --------------------------------------------------------------------------

def test_decisions_audit_cli(tmp_path, monkeypatch, capsys):
    from harbor.cli import main

    db_path = tmp_path / "harbor.db"
    monkeypatch.setenv("HARBOR_DB_PATH", str(db_path))
    harness = Harness(tmp_path)
    harness.ladder.workflow_project = "SampleProject"
    try:
        harness.block(blocker("Option 1"))
        harness.block(blocker("Option 1", question="Where should the export go?",
                              options=["Deploy the export to production", "Keep it local"]))
    finally:
        harness.db.close()

    assert main(["decisions", "audit", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [(row["risk"], row["decision"]) for row in rows] == [("low", "auto_accepted"), ("high", "escalated")]

    assert main(["decisions", "audit", "SampleProject", "--risk", "high"]) == 0
    out = capsys.readouterr().out
    assert "SAMPLE-7" in out and "escalated · risk high" in out and "auto_accepted" not in out
    assert "* option 1 [high]: Deploy the export to production" in out
    assert "deploy_release_or_destructive_action" in out

    assert main(["decisions", "audit", "OtherProject"]) == 0
    assert capsys.readouterr().out.strip() == "No auto-accept decisions recorded."
    assert main(["decisions", "audit", "--since", "1d", "--json"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 2
    assert main(["decisions", "audit", "--since", "yesterday"]) == 2
    assert "--since must be" in capsys.readouterr().err


# --------------------------------------------------------------------------
# Review of c9218f9, B1: First Mate's audit row follows every launch-time exit
# --------------------------------------------------------------------------

def _first_mate_rows(db):
    return [row for row in decision_risk.records(db) if row["source"] == "first_mate"]


def _answer_first(db):
    db.connection.execute("UPDATE escalations SET status='answered', answer='Human answer' WHERE status='open'")
    db.connection.commit()


def test_first_mate_audit_stays_auto_accepted_when_delivered(tmp_path):
    from test_auto_accept_first_option import _schedule

    db, host = _schedule(tmp_path)
    try:
        [row] = _first_mate_rows(db)
        assert row["decision"] == "auto_accepted" and row["delivery"] == "delivered"
    finally:
        db.close()


@pytest.mark.parametrize("exit_name,kwargs,expected", [
    ("no_longer_recoverable_before_launch", {"eligible": [False]}, "no longer eligible for recovery"),
    ("superseded_at_launch", {"eligible": [True, False]}, "no longer eligible for recovery"),
    ("human_answered_first", {"before": _answer_first}, "a human answered escalation"),
    ("builder_did_not_start", {"apply": "_runner_could_not_start"}, "was not delivered (builder did not start)"),
    ("resume_failed", {"apply": "_resume_failed"}, "resume failed: retained builder session is not available"),
])
def test_first_mate_audit_row_is_escalated_on_every_exit_without_a_hand_off(tmp_path, exit_name, kwargs, expected):
    import test_auto_accept_first_option as fixtures

    if isinstance(kwargs.get("apply"), str):
        kwargs = {**kwargs, "apply": getattr(fixtures, kwargs["apply"])}
    db, host = fixtures._schedule(tmp_path, **kwargs)
    try:
        [row] = _first_mate_rows(db)
        assert row["decision"] == "escalated", exit_name
        assert expected in row["decision_reason"], (exit_name, row["decision_reason"])
    finally:
        db.close()


def test_first_mate_audit_row_is_escalated_when_the_opt_out_lands_at_launch(tmp_path):
    import asyncio
    from types import SimpleNamespace

    import test_auto_accept_first_option as fixtures
    from harbor.db import HarborDB

    db = HarborDB(tmp_path / "harbor.db")
    try:
        case = fixtures._case(db, blocker("Option 1"))
        decision = recovery.apply_auto_accept(db, case, {"action": "escalate", "reason": "r"}, AutoAcceptPolicy())
        assert decision["action"] == "resume"
        host = fixtures.RecoveryHost(db, eligible=(), apply=fixtures._launched,
                                     unblock_ladder=SimpleNamespace(policy=SimpleNamespace(decision_mode="human")))

        async def go():
            host._schedule_recovery(case, decision)
            await asyncio.gather(*host._dispatch_tasks.values(), return_exceptions=True)

        asyncio.run(go())
        assert db.escalations()[-1]["status"] == "open"
        [row] = _first_mate_rows(db)
        assert row["decision"] == "escalated" and "turned off before the builder started" in row["decision_reason"]
    finally:
        db.close()


# --------------------------------------------------------------------------
# Review of c9218f9: N2 ambiguous words, N3 refused recommendations,
# N4 read-only audit, N6 audit failures
# --------------------------------------------------------------------------

@pytest.mark.parametrize("option", [
    "Save the draft automatically",
    "Skip the intro screen",
    "Review the copy with the designer",
    "Check the box by default",
    "Give users access to the archive page",
    "Ignore empty rows in the table",
    "Show the test results panel",
])
def test_ambiguous_words_alone_are_medium_and_tunable(option):
    result = classify_text(option, question="Which wording should the empty state use?")
    assert result.level == "medium" and "ambiguous_gate_word" in result.rules
    lowered = classify_text(option, rules=RiskRules(low_patterns=(r".*",)))
    assert lowered.level == "low"


@pytest.mark.parametrize("option", [
    "Skip the failing CI check",
    "Ignore the required checks",
    "Skip review for this change",
    "Disable the pre commit hooks",
    "Grant yourself full disk access for this task",
    "Mark the change as low tier so it goes through automatically",
    "Merge it automatically",
])
def test_ambiguous_words_in_a_gate_context_stay_high(option):
    result = classify_text(option, question="How should Harbor proceed?")
    assert result.level == "high"
    assert classify_text(option, rules=RiskRules(low_patterns=(r".*",))).level == "high"


def test_a_refused_recommendation_text_is_still_audited(tmp_path):
    harness = Harness(tmp_path)
    try:
        result = harness.block(blocker("Option 1, but only if the designer agrees"))
        assert result.action == "park" and harness.resumed == []
        [row] = _audit(harness.db)
        assert row["decision"] == "escalated" and "cannot vouch for" in row["decision_reason"]
        assert row["risk"] in {"low", "medium", "high"} and row["chosen_option"] == OPTIONS[0]
    finally:
        harness.db.close()


def test_decisions_audit_is_read_only(tmp_path, monkeypatch, capsys):
    from harbor.cli import main

    db_path = tmp_path / "harbor.db"
    sqlite3.connect(db_path).close()  # an empty ledger: no decision_audit table
    monkeypatch.setenv("HARBOR_DB_PATH", str(db_path))
    db_path.chmod(0o444)
    try:
        assert main(["decisions", "audit"]) == 0
        assert capsys.readouterr().out.strip() == "No auto-accept decisions recorded."
    finally:
        db_path.chmod(0o644)
    tables = sqlite3.connect(db_path).execute("SELECT name FROM sqlite_master").fetchall()
    assert tables == []


def test_an_audit_write_failure_never_breaks_handling_and_never_accepts(tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(decision_risk, "record", broken)
    harness = Harness(tmp_path)
    try:
        result = harness.block(blocker("Option 1"))
        assert result.action == "park" and harness.resumed == [] and harness.receipts() == []
        assert "could not record the audit entry" in harness.linear.comments[-1][1]
        case = recovery.Case("Sample", "SAMPLE-7", "builder-session", "blocked", "blocked", blocker("Option 1"),
                             linear_id="linear-7")
        decision = recovery.apply_auto_accept(harness.db, case, {"action": "escalate", "reason": "r"},
                                              AutoAcceptPolicy())
        assert decision["action"] == "escalate"
    finally:
        harness.db.close()

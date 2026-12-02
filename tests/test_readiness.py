import pytest

from harbor.config.workflow import load_workflow
from harbor.readiness import BUILDER_SANDBOX_CHANGED, BUILDER_SANDBOX_UNKNOWN, evaluate
from test_workflow_config import config

CTX = {"event":"pre_handoff","fresh":True,"hold":False,"gaps":{},"facts":{"url":"https://example.test/pr/1","head_sha":"a","mergeable":"MERGEABLE","ci":"green"}}


def test_only_harbor_verifiable_facts_gate_readiness(tmp_path):
    policy = load_workflow(config(tmp_path,"reviewed")).config
    assert evaluate(policy,CTX)["status"] == "pass"
    assert evaluate(policy,{**CTX,"event":"pre_merge"})["status"] == "fail"  # human merge
    for change in ({"fresh":False},{"hold":True},{"facts":{**CTX["facts"],"ci":"red"}},{"facts":{**CTX["facts"],"mergeable":"CONFLICTING"}}):
        assert evaluate(policy,{**CTX,**change})["status"] == "fail"
    # Review, risk and proof receipts belong to the skill and never gate here.
    assert "review" not in evaluate(policy,CTX)["reason"]


def test_feedback_is_advisory_by_default_and_ci_can_be_relaxed(tmp_path):
    policy = load_workflow(config(tmp_path,"reviewed",'[evidence]\nci="advisory"\nfeedback="advisory"\n')).config
    result = evaluate(policy,{**CTX,"linear_feedback":[{"id":"c"}],"facts":{**CTX["facts"],"ci":"red"}})
    assert result["status"] == "pass"
    assert result["warnings"] == ["required CI not green","unreplied Linear feedback"]
    policy["evidence"]["ci"] = "required"
    assert evaluate(policy,{**CTX,"facts":{**CTX["facts"],"ci":"red"}})["status"] == "fail"


HEAD = "a" * 40
APPROVAL = {"comment_id": "approval-1", "comment_version": "approval-1:v", "author": "sample-owner", "head_sha": HEAD,
            "pr_url": "https://example.test/pr/1", "approved_at": "2026-09-02T10:01:00Z"}
MERGE = {**CTX, "event": "pre_merge", "head_sha": HEAD, "risk": "medium", "builder_sandbox_change": False,
         "facts": {**CTX["facts"], "head_sha": HEAD}}


def test_owner_approval_waives_human_merge_and_risk_tier_for_its_head(tmp_path):
    policy = load_workflow(config(tmp_path, "minimal")).config
    assert policy["delivery"]["merge_mode"] == "human" and "medium" not in policy["delivery"]["auto_merge_risks"]
    without = evaluate(policy, MERGE)
    assert without["status"] == "fail"
    assert without["reason"] == "human merge required; risk is not eligible for automatic merge"
    result = evaluate(policy, {**MERGE, "owner_merge_approval": APPROVAL})
    assert result["status"] == "pass", result
    assert result["owner_approval"] == {**APPROVAL, "waived": ["human merge required",
                                                               "risk is not eligible for automatic merge"]}
    assert f"owner approval comment approval-1 by sample-owner at head {HEAD}" in result["reason"]
    assert any("approval-1" in item and HEAD in item for item in result["evidence"])


@pytest.mark.parametrize("change", [
    {"owner_merge_approval": {**APPROVAL, "head_sha": "b" * 40}},
    {"owner_merge_approval": {**APPROVAL, "comment_id": ""}},
    {"owner_merge_approval": APPROVAL, "head_sha": "b" * 40},
    {"owner_merge_approval": None},
], ids=["other-head", "no-comment", "context-head-differs", "absent"])
def test_owner_approval_for_another_head_waives_nothing(tmp_path, change):
    policy = load_workflow(config(tmp_path, "minimal")).config
    result = evaluate(policy, {**MERGE, **change})
    assert result["status"] == "fail"
    assert "human merge required" in result["reason"] and "owner_approval" not in result


@pytest.mark.parametrize(("change", "reason"), [
    ({"facts": {**MERGE["facts"], "ci": "red"}}, "required CI not green"),
    ({"facts": {**MERGE["facts"], "mergeable": "CONFLICTING"}}, "PR is not confirmed mergeable"),
    ({"hold": True}, "ticket is held or hold state unknown"),
    ({"fresh": False}, "fresh external evidence unavailable"),
    ({"builder_sandbox_change": True}, BUILDER_SANDBOX_CHANGED),
    ({"builder_sandbox_change": None}, BUILDER_SANDBOX_UNKNOWN),
], ids=["ci-red", "not-mergeable", "held", "stale", "builder-sandbox-change", "builder-sandbox-unknown"])
def test_owner_approval_does_not_waive_fact_gates_or_builder_sandbox(tmp_path, change, reason):
    policy = load_workflow(config(tmp_path, "minimal")).config
    result = evaluate(policy, {**MERGE, "owner_merge_approval": APPROVAL, **change})
    assert result["status"] == "fail"
    assert reason in result["reason"]

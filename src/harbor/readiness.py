"""Pure readiness evaluation over freshly collected GitHub/Linear facts.

Only facts Harbor can verify itself gate a handoff or merge: hold state, PR
identity, mergeability and CI. Review, risk and proof belong to the
work-pipeline skill; Harbor no longer gates on its own receipts for them.
"""
from harbor.device_proof import BUILDER_SANDBOX_CHANGED, BUILDER_SANDBOX_UNKNOWN, builder_sandbox_refusal

__all__ = ["BUILDER_SANDBOX_CHANGED", "BUILDER_SANDBOX_UNKNOWN", "builder_sandbox_failures", "evaluate", "owner_approval"]


def builder_sandbox_failures(context):
    """Why a PR must not auto-merge because of ``[builder]``; empty only when Harbor saw it unchanged.

    ``builder_sandbox_change`` is True, False or None (unreadable). Anything but
    an explicit False, including a missing key, fails closed.
    """
    reason = builder_sandbox_refusal(context.get("builder_sandbox_change"))
    return [reason] if reason else []


def owner_approval(context):
    """The verified owner merge approval for the context's current head, or None.

    ``harbor workflow check`` sets ``owner_merge_approval`` from GitHub facts it
    fetched itself (see ``PREventProcessor.verified_owner_approval``). It
    applies only to the exact head being checked.
    """
    approval = context.get("owner_merge_approval")
    head = context.get("facts", {}).get("head_sha")
    if not isinstance(approval, dict) or not head or approval.get("head_sha") != head:
        return None
    if context.get("head_sha") not in (None, head) or not approval.get("comment_id"):
        return None
    return approval


def evaluate(policy, context):
    facts = context.get("facts", {})
    event = context.get("event", "pre_merge")
    failures = []
    if not context.get("fresh"):
        failures.append("fresh external evidence unavailable")
    if context.get("hold", True):
        failures.append("ticket is held or hold state unknown")
    if not facts.get("head_sha") or not facts.get("url"):
        failures.append("PR identity/head unavailable")
    if facts.get("merged") and event == "pre_merge":
        failures.append("PR already merged; reconcile completion instead")
    if not facts.get("merged") and str(facts.get("mergeable", "")).upper() != "MERGEABLE":
        failures.append("PR is not confirmed mergeable")
    ci = facts.get("ci")
    ci = ci.get("state", ci.get("status")) if isinstance(ci, dict) else ci
    evidence = policy.get("evidence", {})
    gaps = context.get("gaps")
    warnings, disabled = [], []
    problems = {
        "ci": [] if ci in {"green", "success", "passed"} else ["required CI not green"],
        "feedback": (["feedback receipts unavailable"] if gaps is None else
                     ["unreplied feedback"] if gaps.get("unreplied") or gaps.get("unreplied_comments") else [])
                    + (["unreplied Linear feedback"] if context.get("linear_feedback") else []),
    }
    for category, issues in problems.items():
        mode = evidence.get(category, "required" if category == "ci" else "advisory")
        if mode == "required":
            failures.extend(issues)
        elif mode == "advisory":
            warnings.extend(issues)
        else:
            disabled.append(category)
    waived, approval = [], None
    if event == "pre_merge":
        # A verified owner approval for this head waives exactly these two
        # merge-policy gates. Every fact gate above and the [builder] sandbox
        # refusal below still apply.
        approval = owner_approval(context)
        if policy["delivery"]["merge_mode"] != "workflow_checked":
            (waived if approval else failures).append("human merge required")
        if context.get("risk") not in policy["delivery"].get("auto_merge_risks", []):
            (waived if approval else failures).append("risk is not eligible for automatic merge")
        failures.extend(builder_sandbox_failures(context))
    evidence = [facts["url"]] if facts.get("url") else []
    reason = "; ".join(failures) or "configured requirements satisfied"
    result = {"status": "fail" if failures else "pass", "reason": reason, "evidence": evidence,
              "enforcement": "workflow_checked", "warnings": warnings, "disabled": disabled}
    if waived:
        used = (f"owner approval comment {approval['comment_id']} by {approval.get('author')} "
                f"at head {approval['head_sha']} waived: {', '.join(waived)}")
        evidence.append(used)
        result["reason"] = f"{reason}; {used}"
        result["owner_approval"] = {**approval, "waived": waived}
    return result

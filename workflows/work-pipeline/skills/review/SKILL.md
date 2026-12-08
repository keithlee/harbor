---
name: harbor-review
description: Review current-head implementation and durable proof against ticket acceptance criteria.
---
# Review
Read the live ticket, current diff, proof and CI; do not consume implementor reasoning.
Report PASS/FAIL per acceptance criterion with reproducible findings.
Approve only the exact reviewed head. You must not be the implementor of this change.
Do not claim proof for missing live evidence. Do not merge. A human-review handoff does not authorize merge.

Reproduce adversarial cases and verify each acceptance criterion against the current
commit and actual test/proof artifacts. Give findings to the controller, which
returns them to the retained implementor (Codex) or to a fresh implementor spawned
with your findings (Claude Code). Return ONLY one JSON object for your entire final message (no leading prose or Markdown fence). Put AC verdicts and findings in additional fields inside `review` of that final message if needed (not in the verdict you post on the PR):
{"review":{"head_sha":"<full reviewed commit>","verdict":"approve or reject","proof_verified":true,"feedback_digest":"<current readiness feedback_digest>","risk":"low or medium or high","risk_rationale":"<why this tier>"}}
Set proof_verified=false when required proof is missing.

## Risk rating (required)
You rate the delivery risk of the exact reviewed head. `risk` is required and must be exactly
`low`, `medium` or `high` (lowercase). Rate it yourself from the current diff, on the criteria in
`skills/risk`: security (sign-in, access checks, secrets, untrusted input, personal data,
dependencies, CI and deploy configuration), payments and money (what a user is charged or gets
without paying), data changes (schema, migrations, stored records), paid third-party
services (how often and how expensively usage-billed APIs are called), contract changes (APIs,
events, config and formats others depend on), blast radius, reversibility, and any protected paths in the project's pipeline
profile. The number of files a change touches is not a risk factor: never raise or lower your
rating for size. Never copy the builder's `## Risk Analysis` tier or its reasoning; form your rating
before you read it. Explain your reasoning in `risk_rationale`. Keep any existing ticket risk floor;
an implementation or wording change cannot downgrade it. When unsure between two tiers, choose the
higher one.

At `pre_merge` Harbor uses the highest of the Linear floor, the builder's tier and your rating. It
counts your rating only from an `approve` verdict comment for the PR's current head, posted by the
identity that opened the PR. A reject, a stale head, or a missing or invalid `risk` stops an automatic merge.

## Posting the review on the PR
Post TWO PR conversation comments, in this order:

1. **The readable review**, for people. Plain Markdown with no JSON: a one-line approve or reject
   for the short reviewed commit, each acceptance criterion with PASS or FAIL and its evidence, your
   findings, and the risk tier with its rationale. Harbor never parses this comment.
2. **The verdict**, for Harbor. The comment body is exactly the bare JSON object (no prose, no
   Markdown fence around it) with only the required fields, and `risk_rationale` is one short sentence:

   {"review":{"head_sha":"<full reviewed commit>","verdict":"approve or reject","proof_verified":true,"feedback_digest":"<current readiness feedback_digest>","risk":"low or medium or high","risk_rationale":"<one short sentence>"}}

Only the verdict comment counts: Harbor reads the merge-risk rating from it, and the controller counts
review rounds from it. The two comments must agree (same verdict, same head, same risk tier). Put the
per-criterion results and findings in the readable review, never in extra fields of the posted
verdict. Your final message to the controller is still the one JSON object described above.

Obtain feedback_digest from the current `harbor workflow check` result before review. A failed check still reports this digest. New feedback invalidates the previous approval.

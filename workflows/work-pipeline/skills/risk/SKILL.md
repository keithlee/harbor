---
name: harbor-risk
description: Assess current-head delivery risk and proof requirements for a Harbor ticket.
---
Rate the risk of merging the current head: what goes wrong for users, their data or their
money if this change is wrong, and how hard that is to undo. Rate what the change does, not
how big it is.

## What to assess
Read the whole diff. In the PR's `## Risk Analysis` section, answer each of these and name
the changed path behind each answer (write "not touched" when that is the answer):

1. **Security.** Does the change touch sign-in, sessions, access checks or roles; secrets,
   tokens or keys; how untrusted input is handled (injection, cross-site scripting,
   server-side request forgery, path traversal, unsafe deserialization); personal data, or
   what is logged about users; CORS, CSP or other security headers; dependencies or
   lockfiles; CI, build or deploy configuration?
2. **Payments and money.** Does it touch checkout, prices, billing, subscriptions,
   entitlements, free allowances, credits or quotas, refunds, payment-provider calls or
   webhooks, or anything else that decides what a user is charged or gets without paying?
3. **Blast radius and reversibility.** Who is affected if it is wrong, and does reverting
   the commit fully undo it? A revert does not undo a data migration, a deleted or
   rewritten record, a sent message or a charge.
4. **Protected paths.** Any path the project's pipeline profile lists under `protected_paths`.

## Tiers
- `high`: if wrong, the change can expose data or credentials, weaken an access check,
  charge, refund or grant the wrong amount, or lose or corrupt stored data; or a revert
  would not undo it.
- `medium`: it changes behavior in a security or payment area with no failure of that
  kind in view; or it touches a protected path; or it changes behavior the proof does not show.
- `low`: none of the above. A revert fully undoes it, and the proof shows the changed
  behavior working.

When unsure between two tiers, choose the higher one and say what would settle it.

## Size is not risk
The number of files a change touches is not a risk factor. Never raise the tier because a
change is over a file-count budget (such as `risk_budget.max_files` in a pipeline profile),
and never lower it because the change is small. Docs, tests and proof files a project
requires in every PR say nothing about risk. A one-line change to an access check can be
high; a rename across forty files can be low.

## Writing it down
Preserve any existing ticket risk floor. Medium/high risk requires a human merge unless the
project changed `auto_merge_risks`.
Write a `## Risk Analysis` section in the PR body, including rationale, risk tier,
proof links, and `<!-- harbor:risk-sha:HEAD_SHA -->` with the current full commit SHA.
State the tier on its own line inside that section, in exactly this form:

    Risk tier: low

(`low`, `medium` or `high`; no bold, bullets or other text on the line). Harbor
reads only that line, and only when the section carries the current head's marker.
The reviewer rates risk independently in its verdict (`skills/review`). At `pre_merge`
the effective risk is the highest of the ticket's Linear floor, this tier and the
reviewer's current-head rating; none of them can lower another. A missing, stale or
unparseable tier, or a missing reviewer rating, leaves the risk unknown and the
automatic merge fails closed.
A wording decision cannot downgrade delivery risk. Reassess after every push.

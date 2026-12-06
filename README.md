# Harbor

Harbor is a calm, deterministic supervisor for one explicitly configured
project at a time. It
polls Linear and GitHub without making model calls, persists what it sees in
SQLite, hands each ticket to the project's **work-pipeline** in its own
worktree, keeps the same builder session across re-engagement, and gives the
operator a First Mate console in the same terminal. First Mate also monitors
stuck runs and recovers them.

The boundary is deliberate:

> The work-pipeline decides. Harbor watches, wakes, unblocks, and reports.

`harbor init` copies the bundled work-pipeline into `<repo>/.harbor/workflow/`.
To change how tickets are delivered, edit that copy: its `skills/*.md`, its
`workflow.toml` policy and its `config.toml` models.

## Why Harbor exists

Harbor is inspired by Symphony's issue-to-workspace orchestration and
Firstmate's operator-oriented supervision. It addresses two practical
constraints in long-running delivery workflows:

- **Monitoring should be cheap.** Linear and GitHub polling, snapshot
  comparison, wake decisions, heartbeats, and status rendering are ordinary
  deterministic code. A cycle with no actionable Linear or GitHub facts does
  not invoke a model.
- **Delivery policy belongs to the project.** Planning, implementation,
  review, proof, and merge rules vary by repository. Harbor passes the selected
  pipeline document and skill to the builder instead of embedding those rules
  in the supervisor.

Builder and First Mate models, reasoning effort, polling cadence, deadline,
and merge hold are configured in Markdown. Both roles default to Codex.
Set `builder_provider: claude` or `firstmate_provider: claude` and an explicit
Claude model to use the installed Claude Code CLI. A retained builder stays
with the provider that owns its session.

To change First Mate later, edit the selected project’s pipeline: set the
`firstmate` model in the Models table (or `firstmate_model`), and set
`firstmate_provider: codex` or `firstmate_provider: claude`. Use a model ID
or alias supported by that provider’s installed CLI; Harbor passes it through
and does not automatically discover the latest version. For example, choose
`gpt-6-luna` with Codex, or a supported Claude model or alias with Claude
Code. If the workflow defines `skills.blocker_assessment.model`, that model
overrides the pipeline setting for First Mate. Restart Harbor to reload changes.

Harbor records native usage limits in its local ledger and keeps polling
Linear and GitHub. It retries on a healthy poll after the reported reset.
Without a reliable reset time, it waits 5 minutes, then 15 minutes, then
30 minutes between attempts. First Mate and the dashboard show the next
retry time. The existing crash retry budget is separate.

Instead of waiting, a project can opt in to continue on the other provider
(Codex or Claude) with a `[quota_fallback]` section in `config.toml`. A builder
stopped by a usage limit restarts in a fresh session in the same worktree, and
First Mate retries on the fallback provider. See
[Provider fallback on usage limits](docs/configurable-workflows.md#provider-fallback-on-usage-limits-quota_fallback).

On an attached open PR, a GitHub repository owner's `lgtm` or `lgtm merge`
comment (the whole visible comment, optionally ending in `.` or `!`) authorizes the delivery workflow to merge the head Harbor observed before the
comment. HTML comments such as the `<!-- linear:isThreadRoot -->` marker that
Linear's GitHub sync appends are ignored; any other text, including a quote,
makes it an ordinary comment. The builder posts with the project's GitHub token, usually your own account,
so the comment counts only if it was posted while no builder run of the ticket
was active; a `lgtm` during a run reaches the builder as a request but is not
an approval. The approval applies only while that head is unchanged, the PR is
open and the ticket is not held or blocked (a Human Review state counts as held).
For that head, `harbor workflow check --event pre_merge` waives exactly two
gates: `merge_mode = "human"` and a risk tier outside `auto_merge_risks`,
including a missing or stale rating. It
still requires fresh evidence, no hold, a mergeable PR, green CI (and replied
feedback when `[evidence] feedback = "required"`), and it never merges a PR that
changes `.harbor/`. The check reports the comment and head it used under
`owner_approval`. The workflow then merges and updates Linear.
Harbor verifies the merge before removing the retained worktree. The timing
check does not stop a builder that edits Harbor's ledger or times a comment to
land between runs; see
[Owner merge approval](docs/configurable-workflows.md#owner-merge-approval-lgtm).

## Manual multi-project setup

`harbor init` is the quickest path (see
[the work-pipeline workflow](docs/configurable-workflows.md)). Manually, each
user owns a private registry and one pipeline document per project, and each
repository needs its own copy of the work-pipeline. The checked-in
`projects.md` and `templates/pipeline.md` files are neutral format examples;
Harbor never uses them as real product configuration.

```bash
mkdir -p "$HOME/.harbor"
mkdir -p "$HOME/Pipelines"
cp templates/pipeline.md "$HOME/Pipelines/sample-project.md"
cp -R workflows/work-pipeline ~/Projects/SampleProject/.harbor/workflow
$EDITOR ~/Projects/SampleProject/.harbor/workflow/config.toml   # set [controller] model
```

Create `$HOME/.harbor/projects.md` with one row per repository:

```md
| name | repo_path | pipeline_path | linear_project_slug | linear_team | github_repository | base_branch |
| --- | --- | --- | --- | --- | --- | --- |
| SampleProject | ~/Projects/SampleProject | ~/Pipelines/sample-project.md | sample-project-abc123 | SAMPLE | example/SampleProject | main |
| AnotherProject | ~/Projects/AnotherProject | ~/Projects/AnotherProject/.harbor/pipeline.md | another-project-def456 | OTHER | example/AnotherProject | main |
```

Set credentials and select the private registry. Credentials stay in the
environment and must never be written into either Markdown file.

```bash
export HARBOR_PROJECTS_FILE="$HOME/.harbor/projects.md"
export LINEAR_API_KEY="<linear-api-key>"
export SAMPLE_GITHUB_TOKEN="<fine-grained-github-token>" # per project; see below
```

**One GitHub token per project.** Give each project that sets a
`github_repository` its own fine-grained GitHub token, limited to that repository,
with **Contents** and **Pull requests** read and write, and **Checks** and
**Commit statuses** read. Put the token in an environment variable. Name that
variable, never the token itself, with `github_token_env`, either as a column in
the project's registry row or in `.harbor/pipeline.md`:

```markdown
github_token_env: SAMPLE_GITHUB_TOKEN
```

Harbor's GitHub poller, the builder, the builder's child agents (planner,
implementor, reviewer), the builder's REST helper, `harbor workflow check` and
the blocker check that resumes a builder all use this one token. With `github_token_env` set, only that
variable is read. Without it, Harbor reads `GITHUB_TOKEN`, then `GH_TOKEN`.
Harbor never uses your `gh` login. `harbor doctor` fails, and `harbor start`
refuses to start builders, for a GitHub project with no token, and both name the
variable to set. A project without a `github_repository` (for example Linear
only) needs no GitHub token.

Each named project has separate repository, pipeline, Linear scope, GitHub
facts, worktree root, and SQLite custody. `linear_projects` widens one named
project's Linear scope; it is not a way to combine unrelated repositories or
workflows. Run one Harbor process per named repository.

## Verify and start

From the Harbor checkout:

```bash
cd ~/Projects/harbor
uv sync
uv run harbor doctor SampleProject
uv run harbor start SampleProject
```

The selected private registry resolves `SampleProject` to its repository, Linear project, GitHub
repository, base branch, and live pipeline document. `doctor` verifies the
Linear connection and that the configured project scope exists. `start` then
opens the `first-mate>` prompt, starts model-free polling, and schedules any
eligible builder dispatch in the background so the prompt remains usable
while an agent works.

`start` also settles the builder environment once: every builder inherits the
project, registry and ledger paths, the project's GitHub token (with
`github_token_env` set, only that variable: Harbor removes a broader
`GITHUB_TOKEN`, `GH_TOKEN`, `GH_ENTERPRISE_TOKEN` or `GITHUB_ENTERPRISE_TOKEN`
from the builder environment), and a Harbor
`harbor` shim first on `PATH` (kept under `~/.local/state/harbor`), so
builders run plain `harbor workflow check --ticket <ID> --event ...`. Harbor
refuses a shim location inside a directory its sandbox lets builders write, so
with `[builder] sandbox = true` (and for Codex builders) a builder cannot change
the shim. A default Claude builder runs with the Bash sandbox off and can write
it like any other file the runner account owns; see
[Claude builder permissions and sandbox](#claude-builder-permissions-and-sandbox).
`doctor` prints these
settings (never a token value) and checks that `harbor` resolves to the shim in
plain, login and interactive shells.
See [Delivery runtime binding](docs/configurable-workflows.md#delivery-runtime-binding).

Linear and GitHub API credentials are external-service credentials, not model
calls. Linear uses `LINEAR_API_KEY` or `HARBOR_LINEAR_API_KEY`; the GitHub
poller uses the project's token (the variable named by `github_token_env`, or
`GITHUB_TOKEN`/`GH_TOKEN`) when GitHub facts are configured. The
builder uses the same token for its own GitHub work through Harbor's REST
helper (default) or an opt-in GitHub MCP server; see
[GitHub transport](docs/configurable-workflows.md#github-transport-github).

For a read-only one-cycle check:

```bash
uv run harbor start SampleProject --once
uv run harbor start SampleProject --shadow
uv run harbor facts SampleProject --json
uv run harbor status SampleProject --json
```

`--shadow` computes wake decisions and prints `WOULD WAKE` lines without
dispatching, queuing, or writing Linear/GitHub. `facts` performs the read-only
PR-facts query; `status` reads the local runtime ledger.

## The work-pipeline workflow

Harbor runs exactly one workflow: the project's copy of the work-pipeline in
`<repo>/.harbor/workflow/`. There are no packages or presets to choose. Edit
the copy to change the dev workflow, and inspect the effective policy with
`harbor workflow inspect`. Edits are adopted on the next builder turn, not
treated as a blocker. See [the work-pipeline workflow](docs/configurable-workflows.md)
for layout, models, recovery, the watchdog and migration from older setups.

## Local web dashboard

Add `--web` when you start your project:

```sh
uv run harbor start SampleProject --web
```

Open `http://127.0.0.1:8765/` to view ticket activity or chat with First Mate.
Use Command+Enter to send a chat message. To record decisions, open the full
launch link printed by Harbor. The dashboard listens only on loopback.
Use `--web 8766` to choose another port, for example when monitoring a second
project in another Harbor process. The selected project's registry and existing
dispatch rules apply to both interfaces.

The page refreshes ticket, builder, PR, and escalation status every five seconds
from the supervisor's current snapshot. Ask First Mate in the chat panel. Recent
turns supply context for follow-up questions and the browser clears the chat on
reload. The **Answer** button records an operator decision through the same
retained-session queue as `/answer`. Keep the Harbor terminal open while using
the page. Type `/exit` there to stop both interfaces.

## Same-terminal First Mate workflow

There is no `harbor ask` or project-name prefix for questions. Once
`harbor start SampleProject` is running, type a plain question directly. Slash
commands are deterministic and do not invoke a model; plain text sends one
question to the configured First Mate model with the detailed status digest.

```text
first-mate> /status
Harbor: RUNNING · SampleProject · Linear healthy
SAMPLE-33  In Progress  Update the README  builder running
Run details and history: /status --full

first-mate> What is the fleet waiting on?
<one Luna answer based on the refreshed fleet digest>

first-mate> /hold on SAMPLE-42
Harbor: HOLD ON · SAMPLE-42

first-mate> /hold off SAMPLE-42
Harbor: HOLD OFF · SAMPLE-42

first-mate> /pause Stopping for the evening
Harbor: PAUSED · Stopping for the evening

first-mate> /resume
Harbor: RUNNING

first-mate> /retry SAMPLE-42
Harbor: same builder retried · SAMPLE-42 · waiting

first-mate> /exit
Harbor: STOPPED
```

The commands are:

| Command | Effect |
| --- | --- |
| `/status` | Show current Linear tickets, their builder status and PR facts, and open escalations. Zero model calls. |
| `/status --full` | Include retained runs, session IDs, retry and execution details, and past outcomes. |
| `/hold on/off <ticket>` | Change the durable merge hold for exactly one observed ticket. This does not pause polling or other agents. |
| `/pause [reason]` | Pause the whole supervisor: no new dispatches or resumes; a running builder is allowed to finish and its deadline is suspended. |
| `/resume` | Re-enable dispatch/resume, restart deadline accounting, and perform a fresh poll. |
| `/answer <escalation-id> <answer>` | Record an operator decision, mark the escalation answered, and attempt to resume the retained builder session. `Citation: path:line` is optional; without it the answer is cited to the operator and is still reused for an identical future question. |
| `/retry <ticket>` | Explicitly recover a terminated, orphaned, or failed builder in its retained Codex session and worktree. Running/waiting builders and missing session/worktree state are refused. |
| `/kill [run-id]` | Request termination through an installed process-owner hook; reports when no hook is available. |
| `/exit` | Stop polling, heartbeat, and active dispatches, then close the foreground console. It does not create a replacement agent. |
| `/help` | Print the command list. |

`/hold` is intentionally not an alias for `/pause`: a hold is per-ticket
merge policy stored in Harbor's ledger, while pause is a whole-supervisor
lifecycle control. `hold_all`/`hold` in `pipeline.md` supplies the default
shadow policy for newly observed work; the command changes one ticket's local
operational flag.

## Architecture

The blue nodes are Harbor's deterministic control plane. The amber nodes are
the model-consuming work. Linear and GitHub remain external authorities;
SQLite stores operational custody and receipts, not a second copy of project
truth.

```mermaid
flowchart LR
    subgraph external["External authority"]
        LIN["Linear<br/>tickets and states"]
        GH["GitHub<br/>PRs, CI, and reviews"]
    end

    subgraph harbor["Harbor control plane - model-free"]
        POLL["Scoped API poll"]
        SNAP{"Actionable wake?"}
        WAKE["Idempotent wake decision"]
        HEART["Heartbeat and /status"]
        DB[("SQLite<br/>operational custody")]
        REM["Deterministic remediation<br/>and capability adapters"]
        WT["Isolated Git worktree"]
        VERIFY["Verify merge receipt<br/>and clean worktree"]
    end

    subgraph agents["Model-consuming work"]
        BUILD["Persistent Codex builder<br/>pipeline and skill"]
        MATE["First Mate<br/>questions and blocker triage"]
    end

    OP["Operator"]

    LIN -->|"read scoped tickets and comments"| POLL
    GH -->|"read attached PR facts"| POLL
    POLL --> SNAP
    SNAP -->|"no"| HEART
    SNAP -->|"yes"| WAKE
    WAKE --> DB
    WAKE ==>|"Todo: dispatch once"| WT
    WT ==> BUILD
    BUILD ==>|"skill writes PR and merges"| GH
    BUILD ==>|"skill owns Done transition"| LIN
    GH -.->|"CI or review changed"| POLL
    WAKE ==>|"resume same session"| BUILD
    BUILD -.->|"blocked"| REM
    REM -.->|"judgment required"| MATE
    OP <--> MATE
    OP -->|"hold, pause, answer"| WAKE
    GH -->|"exact PR observed merged"| VERIFY
    VERIFY --> DB

    classDef externalNode fill:#f3f4f6,stroke:#4b5563,color:#111827;
    classDef controlNode fill:#dbeafe,stroke:#2563eb,color:#1e3a8a;
    classDef modelNode fill:#fef3c7,stroke:#d97706,color:#78350f;
    classDef operatorNode fill:#f3e8ff,stroke:#9333ea,color:#581c87;
    class LIN,GH externalNode;
    class POLL,SNAP,WAKE,HEART,DB,REM,WT,VERIFY controlNode;
    class BUILD,MATE modelNode;
    class OP operatorNode;
```

Harbor's GitHub client is query-only. GitHub mutations in the diagram belong
to the builder acting under the configured skill. Harbor itself may make only
narrow, cited Linear progress or escalation writes; the skill owns the normal
delivery workflow and terminal `Done` transition.

## Example workflow: Linear to Done

1. Harbor polls the named project's configured Linear scope and active states.
   `Backlog` is excluded.
2. It reads GitHub facts only for PRs attached to those active Linear tickets.
3. Harbor hashes the normalized Linear snapshot, then evaluates current GitHub
   facts even when that Linear snapshot is unchanged. If neither source yields
   an actionable wake, the cycle ends without a model call.
4. An eligible, unblocked `Todo` ticket produces one idempotent build wake.
5. Harbor creates a dedicated worktree from the configured base branch and
   starts the configured builder with the ticket facts and raw pipeline
   document.
6. The delivery skill owns planning, implementation, tests, commits, the PR,
   review responses, proof, risk policy, and the merge decision.
7. When CI or review facts change, Harbor resumes the retained builder session
   instead of creating a replacement agent.
8. After GitHub reports the exact PR as merged, Harbor records the merge receipt
   and only then removes the ticket worktree.

If a builder is blocked, Harbor first tries deterministic remediation. A
remaining blocker goes to the configured First Mate for cited triage, then to
the operator when judgment or authority is required. An operator answer resumes
the retained builder session when it is still available.

Every escalation is recorded before Harbor comments or notifies, so a missing
desktop notifier never loses it. The Linear comment and notification name the
escalation id. Answer with `/answer <id> <answer>`, or reply on the Linear
ticket with a comment that starts with `Answer:`. Any human comment resumes the
same builder, but only an `Answer:` reply created after the escalation opened,
or `/answer`, marks it answered and replaces its stored reusable answer. A newer ladder result for the ticket supersedes an
older open escalation, and only an answer, a clean handoff, or a verified merge
closes one.

A builder that blocks again with a question that is already open on the same
ticket (compared ignoring whitespace and case) adds no escalation row, Linear
comment or notification: it stays parked on the open escalation. Harbor
resumes such a run automatically only once something changed since it parked:
the escalation was answered, the workflow config digest changed, or the
ticket's PR head changed. An answered, resolved or superseded question asked
again is a new escalation.

Harbor also enforces a handoff gate. Every same-session resume lists external
PR comments with no observed reply marker and a risk analysis that does not
name the current head. If the builder still merges or parks for human review
with either gap, or with a PR Linear still has not attached after three polls,
Harbor opens a `handoff_gate` escalation. A clean park, and a
builder that stops as failed, terminated, or orphaned, notifies the operator.

## Token efficiency

| Path | Model usage | Current behavior |
| --- | --- | --- |
| Linear/GitHub polling | None | Ordinary API calls scoped to configured tickets and attached PRs. |
| Snapshot, wake, heartbeat, and `/status` | None | Deterministic code; cycles with no actionable wake do not invoke an LLM. |
| SQLite receipts and restart recovery | None | Retains ownership, idempotency, run, session, escalation, and merge evidence. |
| Builder | Yes | Runs the configured delivery pipeline only after an actionable wake. |
| First Mate | Yes, on demand | Invoked for a plain-language question or blocker triage, not routine polling. |

Same-session re-engagement preserves the builder's context instead of silently
starting a replacement. Harbor can record runner-reported cost, but it does not
enforce a per-task token limit. `deadline_minutes` is a time boundary, not a
token budget.

## What each developer can swap

| Developer choice | Change now | Harbor keeps owning | Current limit |
| --- | --- | --- | --- |
| Project identity | `harbor init` or a private registry via `HARBOR_PROJECTS_FILE`; repository, pipeline, Linear scope, GitHub repository, and base branch | Polling, worktree isolation, and custody | One Harbor process per project |
| Builder and First Mate models | `.harbor/workflow/config.toml` (controller, planner, reviewer, implementor, first_mate) | Wake lifecycle and same-session resume | Available models depend on the runner |
| Delivery flow | Edit the project's `.harbor/workflow/` copy of the work-pipeline (skills, policy, hooks) | Scheduling, liveness, escalation, recovery, receipts, and worktree lifecycle | Review, risk and proof are enforced by the skill, not by Harbor |
| Supervision policy | Poll and dispatch states, cadence, deadline, hold, checks, worktree root, and rework cap | Idempotency and safety boundaries | A deadline is not a token budget |
| Execution harness | Implement and inject another runner | Worktree dispatch and run lifecycle | Codex is the only built-in production runner |
| Tracker | Extend the client and poller boundary | Snapshot, wake, and receipt model | Linear is the only built-in tracker |

Editing the work-pipeline does not change Harbor's supervision contract: the
workflow receives the same ticket facts, worktree, wake and re-engagement
lifecycle, and status context.

### Heartbeat

The heartbeat is an independent, model-free loop. `heartbeat_seconds` defaults
to 60 and is configurable in the pipeline document. Each event carries the
project, lifecycle, health, publication time, snapshot hash, last observed
activity, and idle seconds. The terminal prints a heartbeat line; `/status`
shows the detailed run and waiting state when you need to know what the agent
is doing. Heartbeats do not poll an LLM, alter Linear/GitHub, or make wake
decisions.

### External authority and local custody

Linear and GitHub remain authoritative for external state:

- Linear owns ticket state, ticket comments, project scope, and ticket-to-PR
  attachments. The builder skill owns normal progress and the terminal `Done`
  transition after a verified merge. Harbor's unblock ladder may write a
  cited progress comment and park an owned ticket in `Blocked` or `Human
  Review`; it never writes `Done`.
- GitHub owns PR state, head SHA, checks, reviews, review threads, comments,
  and merge state. Harbor's GitHub client is query-only. The builder skill is
  the only component that posts PR comments, addresses review comments,
  computes/writes risk proof, or merges.

### Blocker decisions and automatic recovery

The project's `.harbor/workflow/workflow.toml` controls `[decisions] mode`
(`bounded`, `cite_only`, or `human`) and `[recovery]` crash retries
(`delays_seconds`, `max_attempts`; default 30, 120 and 300 seconds).
`pipeline.md` keeps `unblock_attempts` and `decision_authors`. Invalid settings
fail configuration loading. Budgets survive restarts.

Before triage, First Mate reads the current ticket description and paginated
comments, checks repository authority and observed changed paths, and looks
up answers from the same project. Bounded mode permits a supplied reversible
implementation option within AC; it records the option, rationale and next
step on Linear. It cannot change protected paths or reconcile conflicting
instructions automatically. Escalations include evidence, options,
recommendation and prior attempts. When the builder recommends its first
option and Harbor classifies that option as low risk, Harbor accepts it
automatically and resumes the builder (on by default, low risk only;
`[decisions] auto_accept_first_option = false` or `mode = "human"` opts out).
Medium- and high-risk options go to a human. Every classification is recorded
in the ledger; `harbor decisions audit [PROJECT] [--since 7d] [--risk high]
[--json]` lists them, and `[decisions.risk]` tunes the rules (see
`docs/configurable-workflows.md`, "Risk classification").
It only does so for a decision kind whose `recommended_option_index` is 0 and
whose option is plain-prose ASCII. It does not do so for a blocker that touches
a protected path, a merge-ready run, an answer a required `blocker` hook
blocks, or past `max_auto_accepts` per run or `max_auto_accepts_per_ticket` per ticket. The answer does not authorize a
merge, is not an owner lgtm, and grants no permission beyond what option 1 says. Word-matching checks also send a
question to a human when it mentions a protected name, repeats an earlier
auto-accepted question (80% word overlap), sounds conditional, or uses
keywords suggesting money, deletion, credentials or gate changes. They match
words, not meaning, so synonyms and rewordings get through. An
auto-answer gives the builder no capability it did not already have; the
builder sandbox (off by default for Claude builders), the merge gate and
branch protection are the boundaries.
Projects where product decisions carry cost or data risk should opt out; see
`docs/configurable-workflows.md`. Empty `decision_authors` accepts visible
ticket participants; configure Linear user IDs to restrict comment authority.

Unexpected builder exits and failed First Mate invocations receive bounded
retries. Harbor preserves the builder's native session, exact worktree and
remaining execution budget. Explicit termination, cancellation, pause, hold,
completed/canceled tickets and unresolved dependencies prevent automatic
recovery. Missing custody or exhausted budgets require operator action.
A resumed decision stays `resume_pending` until a later successful delivery
result shows progress. `/status --full` includes stop reason and retry receipts.
First Mate decisions do not relax PR proof, review or merge gates.

#### First Mate monitor and recover

Every poll, First Mate reviews runs that are stuck: blocked runs older than
`recheck_minutes`, running builders with no activity for `stall_minutes`,
failed or orphaned runs whose crash retries are spent, and watchdog flags. It
proposes one action (`resume` with a concrete instruction, `retry`,
`fresh_session`, `wait` or `escalate`), and Harbor validates it
deterministically. Product, design and sensitive blockers always escalate to a
human. Each run gets `max_recoveries` attempts, re-checked every
`recheck_minutes` (only a model usage limit backs off, to 30 then 60 minutes),
and at most one fresh session (a new builder session in the same worktree).
A spent budget escalates once and never loops. First Mate's model is called
again for a run only when its status, final result or PR head changed since
the last answered check, or, for a blocked run, its open escalation was
answered or the workflow config digest changed (a watchdog flag is always
shown); an unchanged run is skipped without a new `first_mate_recoveries` row. Every action posts a
`[First Mate recovery]` Linear comment, notifies the operator and is recorded
in `first_mate_recoveries`. Settings live in `[first_mate]` in `config.toml`.

#### Progress watchdog

`harbor watch SampleProject` runs separately from `harbor start`. It reads the
supervisor heartbeat (`~/.harbor/heartbeat-<project>.json`) and the ledger,
and flags runs with no new commit or receipt for `--minutes` (default 30), the
same question answered or the same comment re-delivered three or more times,
merged worktrees still waiting for cleanup, and a stale supervisor heartbeat.
Flags become `watchdog.flag` events that First Mate handles on the next poll.
Stuck cleanups are retried deterministically, with no model call. The watchdog
never modifies worktrees, Linear or GitHub.

The isolated scenarios in `tests/test_blocker_recovery.py` use real killed
subprocesses, Git worktrees and SQLite with mock Linear HTTP responses and
scripted model outputs. They do not send production tickets to agents.

SQLite at `~/.harbor/harbor.db` is runtime custody, not a competing source of
truth. It records ownership, idempotency keys, snapshots/events, run/session
identity, liveness, review-thread observations, blocker/escalation history,
resolutions, and merge/cleanup receipts. This is what lets Harbor resume the
same builder and avoid duplicate dispatches after a restart. A fresh poll
reconciles external state; local rows never override Linear or GitHub.

## Configuration

Copy the neutral template to the pipeline path named in the private registry:

```bash
cp templates/pipeline.md "$HOME/Pipelines/sample-project.md"
```

To change a project's workflow, edit `<repo>/.harbor/workflow/`, then run
`harbor doctor <name>`. Existing users keep their private
registry and project-owned pipelines when the Harbor CLI itself is upgraded;
an update changes executable code, not those configuration files.

Edit the Markdown document as data. The important fields are:

```md
### Playwright browser for web proof

Set `playwright_browser_image` in a project's pipeline to give its Codex
builder a disposable Playwright browser. The image must already exist in
local Docker and must be pinned by digest or image ID. Install the Playwright
server in the image at the same major and minor version as the repository
client. For example, for Playwright 1.60.0:

```sh
docker build -t harbor-playwright:1.60.0 - <<'DOCKERFILE'
FROM mcr.microsoft.com/playwright:v1.60.0-noble
RUN npm install -g playwright@1.60.0
DOCKERFILE
docker image inspect --format '{{.Id}}' harbor-playwright:1.60.0
```

Set the printed image ID in the pipeline and restart Harbor so it reloads
the project. The builder receives `HARBOR_PLAYWRIGHT_WS_ENDPOINT` when the
browser is ready. Use the repository's `chromium.connect` with that endpoint,
and set `exposeNetwork` to the local app host and port when capturing a local
server. Write screenshots from the client to the worktree. When
`HARBOR_PLAYWRIGHT_REQUIRED=1` and the endpoint is absent, consult the
builder's runtime message for the Docker or image error.

Harbor uses a network-enabled Codex workspace permission profile for this
option. The browser runs in Docker with no worktree or credential mounts.
Harbor removes it at the end of each invocation and starts a fresh browser
when the same builder session resumes.

### Dependency installs before each builder turn

A builder cannot reliably install dependencies itself. Claude Code's sandbox
refuses to write or delete the files it protects (`.gitmodules`, `.idea/`,
`.vscode/` and so on), even deep inside `node_modules`. So a sandboxed
`pnpm install` can delete `node_modules` and then fail to write it back
(`ERR_PNPM_EPERM ... .gitmodules, Operation not permitted`). The worktree then
cannot run until a person reinstalls outside the sandbox.

This hits a Claude builder with `[builder] sandbox = true`. It also hits a
Codex builder, whose `workspace-write` sandbox cannot write `~/.npm`, so
`npm install` fails there. A Claude builder with the Bash sandbox off (the
default) can install for itself.

Harbor can install instead. This is opt-in per project, in
`<repo>/.harbor/workflow/workflow.toml`:

```toml
[builder]
pre_turn_install = true   # absent or false: off
```

Without it nothing changes: Harbor runs the project's `install_command` (from
`pipeline.md`) once, when it creates a worktree, unsandboxed, as before. With
it, Harbor runs that creation-time install in its install sandbox (below), and
before each builder turn after that, Claude and Codex alike and only after the
launch is authorized, it runs the command again when either of these holds:

- a dependency input changed since Harbor's last install. Inputs are matched
  case-insensitively at any depth: `package.json`, lockfiles, `.npmrc`,
  `.pnpmfile.cjs`, `.yarnrc(.yml)`, `pyproject.toml`, `requirements*.txt`,
  `Gemfile(.lock)` and similar, plus `patches/`, the patch files
  `pnpm.patchedDependencies` names, Yarn's `.yarn/{patches,plugins,releases}`
  and the command itself;
- the install output is missing or unfinished, for example no `node_modules`,
  or no `node_modules/.modules.yaml` after `pnpm`.

Harbor records the hashes per worktree in its own SQLite ledger
(`dependency_installs`) and logs each check
(`Harbor: dependencies for <ticket>: ...`). The builder's prompt says what
Harbor did and tells the builder not to run install commands itself.

**With the opt-in, every install runs in Harbor's install sandbox.** An install runs code that
the worktree chooses. That includes lifecycle scripts and any file they call,
`.pnpmfile.cjs`, `.npmrc` settings such as `git=` and `node-options=`, and
whatever packages it fetches. The builder can edit all of it. Hashing inputs
cannot prove that this code was reviewed, so Harbor does not try. On macOS it
runs every install it starts, at worktree creation and before a turn, under its
own `sandbox-exec` profile, generated per run (`harbor.install_sandbox`):

- **Writes** go only to the worktree, to a package cache private to that
  worktree (`~/.harbor/install-cache/worktrees/<hash>/`: npm cache, pnpm store,
  uv, Yarn, bun, node-gyp, corepack), and to a private `TMPDIR`. No two
  worktrees share a cache, so one ticket's install cannot plant code that
  another ticket's install runs. The empty npm user config Harbor gives npm is
  new for every run, read-only and outside every writable path. Playwright,
  Cypress, Electron and Puppeteer downloads also go to that private cache
  (`PLAYWRIGHT_BROWSERS_PATH`, `CYPRESS_CACHE_FOLDER`,
  `ELECTRON_CACHE`, `electron_config_cache`, `PUPPETEER_CACHE_DIR`). Your own
  `~/Library/Caches` and `~/.cache` are never writable, so an install cannot
  plant a browser or a node-gyp header that your tools run later. The
  worktree's `.git` link and the repository's git directory can be neither
  read nor written, so an install cannot plant git hooks.
- **Reads** are an allowlist: the worktree, its private cache, system and
  developer-tool paths (`/System`, `/usr`, `/bin`, `/sbin`, `/private/etc`,
  `/Library/Developer`, Xcode and similar), only the toolchain directories of
  `/opt` prefixes (`bin`, `sbin`, `Cellar`, `opt`, `lib`, `include`, `share` and
  the like, never `etc` or `var`), and Node, Python and
  package-manager installs. Those are the directories on Harbor's `PATH` (outside
  `$HOME`, with the prefix above each `bin`; under `$HOME`, only that exact
  directory, so `~/.cargo/bin` does not open `~/.cargo`) and known
  version-manager roots under `$HOME`
  (`.nvm/versions`, `.volta`, `.asdf/installs`, mise, fnm, uv's Pythons,
  `Library/pnpm`, `.local/bin`, `.bun/bin`, `.pyenv/versions`, `.cargo/bin` and
  similar). Everything else under `$HOME` is unreadable, including other
  repositories, shell history, browser data and tool credentials such as
  `~/.cargo/credentials.toml`. `stat()` works everywhere, so file names and
  sizes can be probed, but not contents. Credential locations (`~/.ssh`,
  `~/.config/gh`, `~/.harbor`, `~/.npmrc` and others), the operator's main
  checkout and Harbor's own code, virtualenv and ledger stay denied even if a
  `PATH` entry contains them. So do files named `credentials`,
  `credentials.toml` (and `.json`, `.yml`, `.ini`, ...), `.netrc`, `.pypirc`,
  `.git-credentials`, `npmrc`, `.npmrc`, `pip.conf`, `pip.ini`, `.yarnrc`,
  `.yarnrc.yml`, `bunfig.toml` and `auth.toml`, wherever they sit outside the
  worktree. That includes `~/.cargo/credentials.toml`,
  `~/.local/share/uv/credentials/`, a Node install's own `etc/npmrc` (nvm,
  asdf, Homebrew) and a Python install's `pip.conf`. npm gets empty user and
  global config files instead, and pip gets `PIP_CONFIG_FILE=/dev/null`, so a
  token in your global npm or pip config does not apply to these installs.
  `/usr/local/etc` and `/usr/local/var` are closed, except TLS certificates
  under `etc/openssl*` and `etc/ca-certificates`. Devices are limited to
  `/dev/null`, `/dev/zero`, `/dev/random`, `/dev/urandom`, `/dev/fd` and the
  install's own `/dev/tty`. Your terminals (`/dev/ttys*`) can be neither read
  nor written.
- **Services**: the profile starts from `(deny default)` and imports Apple's
  `system.sb` for the basics, which grants more system services than Harbor's
  own list (logging, user lookup, DNS, network configuration and TLS trust).
  For example, `notifyutil` works. Explicitly denied: the keychain, `open`
  (LaunchServices), Apple Events (`osascript`), `launchctl submit`, the SSH
  agent and any other unix socket. Listening is denied too, so an install
  cannot bind or accept a connection on any port. Host network state
  (`netstat`) and hardware identity (`system_profiler`) are not readable. The
  interface list and DNS configuration are, because resolution needs them. It also gets no information about processes outside the
  sandbox. `launchctl print`, which would show every launchd job's
  `EnvironmentVariables`, is refused, and so are other processes' command
  lines (`ps`, `KERN_PROCARGS2`).
- **Network**: outbound TCP to any host and port, except this machine's own
  loopback services (`localhost`), which are blocked. LAN hosts, link-local
  addresses and cloud metadata endpoints (`169.254.169.254`) are reachable. `sandbox-exec` cannot
  filter by host name, so Harbor cannot limit egress to your registries.
  Anything the install can read can be sent anywhere. That covers the
  worktree, the toolchain and system paths above, the worktree's cache, and
  the environment variables below. Do not put secrets in any of those, such as in a
  `PATH` directory or in a toolchain directory under `/opt`.

The environment is an allowlist too. Only `PATH`, `HOME`, user and locale
variables, proxy variables, CA-bundle variables, version-manager roots,
`npm_config_*`, and `YARN_`, `PNPM_`, `COREPACK_`, `UV_` and `PIP_` variables
that do not look like secrets pass through. So do the registry tokens
`NPM_TOKEN` and `NODE_AUTH_TOKEN`. Cloud keys, API tokens, database URLs and
everything else in Harbor's environment are dropped, as are Harbor's own
credentials and `SSH_AUTH_SOCK`. What does pass is readable by install scripts
and can be sent out: registry tokens, `npm_config_*` auth settings, and
credentials embedded in a proxy URL. Harbor finds the package manager by absolute path on its own `PATH`,
ignoring relative and worktree entries such as `node_modules/.bin`. It pins
pnpm to the installed version (`--config.manage-package-manager-versions=false`),
so a `packageManager` field cannot make it download and run another one.

Install scripts run, because the sandbox contains them. A project can switch
them off with `[builder] dependency_scripts = "off"` in
`.harbor/workflow/workflow.toml`. That is a preference, not a security setting.

**What the sandbox changes for installs.** Your registry tokens in `~/.npmrc`
are not readable. A private registry needs its token in the environment
(`NPM_TOKEN`, `NODE_AUTH_TOKEN`), referenced from the project's `.npmrc`; such
a token is visible to install scripts. Dependencies over `git+ssh` do not work,
because there is no SSH agent and no `~/.ssh`. An install that runs `git` in
the worktree (`husky install`) cannot. The first sandboxed install downloads
packages into Harbor's own cache instead of reusing yours. Browsers and
binaries that a postinstall downloads (Playwright, Cypress, Electron,
Puppeteer) land in Harbor's private per-worktree cache, not in
`~/Library/Caches`. A builder that runs them later must install them itself,
or set the same variable. A toolchain outside `PATH` and outside the known
version-manager roots is unreadable; put it on Harbor's `PATH`.

**Linux.** There is no install sandbox there. Harbor refuses the pre-turn
reinstall with a `dependency_install` blocker that says to install by hand, and
`harbor doctor` reports the opt-in as not working on that host. The
creation-time install still runs uncontained on the base branch's files, with
Harbor's credentials removed.

`harbor doctor PROJECT` prints a `Dependency installs:` line that says whether
the pre-turn reinstall is on and which install sandbox it uses.

If the install fails or is refused, Harbor does not start the turn. The run is
`blocked` with a `dependency_install` blocker whose evidence is the literal
error. Rung-0 remediation never acts on that kind. The ladder escalates it
once, and the wake is not replayed every poll. Fix the cause, then answer the
blocker (`/answer` or a ticket comment), and Harbor installs again before the
resumed turn. When a builder itself reports `Cannot find module`, rung 0 runs
no package manager. With the opt-in it marks the worktree for a reinstall,
which the resumed turn's sandboxed install performs. Without it, rung 0 reports
that it could not fix the blocker, and the ladder escalates to you.

`install_command: none` turns off both installs. An unset `install_command` is
not "none": `harbor start` requires an explicit value, and `WorktreeManager`
fills in `pnpm install` without one.

### Claude builder permissions and sandbox

Claude builders default to `auto` permission mode with the Bash sandbox off.
Shell commands that Claude approves run with the runner account's OS access.
Use an isolated runner when the account has access to unrelated files or
credentials. Set either option independently in
`<repo>/.harbor/workflow/workflow.toml`:

```toml
[builder]
sandbox = true
permission_mode = "dontAsk"
```

This pair restores the previous defaults. `permission_mode` accepts `auto` or
`dontAsk`. Do not set `dontAsk` with the sandbox off: without the sandbox's
automatic approval it refuses nearly every Bash command except Harbor's
pre-approved `harbor` commands and GitHub helper prefix.

Under the default, a Claude builder acts as the runner account: its Bash can
write the main checkout, `.harbor/`, the project registry, Harbor's ledger,
the builders' `harbor` shim (`~/.local/state/harbor/builder-bin/<id>/harbor`),
Harbor's own install (its `.venv` Python and source directory), the `codex` and
`claude` executables on Harbor's `PATH` when the account owns them (for example
under `/opt/homebrew/bin` or `~/.local/bin`) and the repository's `.git`
(hooks, config), and Claude's auto-mode classifier is
the only check. Code Owner review on a tracked `.harbor/` only covers changes
made through a PR, not these direct writes. On shared machines, or wherever
that matters, set `sandbox = true` (and `dontAsk` if wanted). See
[Trust model](docs/configurable-workflows.md#trust-model). Harbor rereads them for every builder turn, so a change applies from
the next turn; use `harbor doctor PROJECT` to see the requested mode and
sandbox setting.

Two sandbox widenings apply when `sandbox = true`:

```toml
[builder]
allowed_domains = ["fonts.googleapis.com", "fonts.gstatic.com"]   # exact host names
allow_tmp = true                                                  # Bash may write /tmp
```

- `allowed_domains` adds exact host names to the Bash network allowlist, for
  builds that fetch from them (for example `next build` and Google Fonts). Any
  command the builder runs can then send data to those hosts. A wildcard,
  scheme, port, path, IP address or duplicate stops Harbor instead of being
  widened.
- `allow_tmp` makes `/tmp` (and `/private/tmp` on macOS) writable, for tests
  that hardcode `/tmp`. `/tmp` is shared with every process on the host, so
  the builder can read and overwrite other programs' temp files and leave files
  behind. Code that uses the temp directory (`tempfile`, `os.tmpdir()`) works
  without it, so prefer fixing such tests.

`harbor doctor` shows both. See
[Claude builder file tools, extra hosts and `/tmp`](docs/configurable-workflows.md#claude-builder-file-tools-extra-hosts-and-tmp-builder).

### Emulator, simulator and local web proof for Claude builders

With `sandbox = true`, a Claude builder's Bash sandbox blocks `adb`, `xcrun simctl` and local dev
servers by default. To let it capture that proof on macOS, opt in per project
in `<repo>/.harbor/workflow/workflow.toml`:

```toml
[builder]
device_proof = ["android", "ios", "web"]   # any subset; absent means off
```

What each platform turns on:
- With `sandbox = true`, `android` and `web` let Bash commands bind and
  connect to local ports (`network.allowLocalBinding`).
- With `sandbox = true`, `ios` lets them drive two named iOS Simulator
  services (`network.allowMachLookup`).
- Before each launch, Harbor boots one emulator and one simulator outside the
  sandbox if none is running. It tells the builder the result, quoting the
  literal error if a boot fails.
- With `web`, the builder can screenshot a local page with Playwright; inside
  the sandbox it must launch Chromium with `--single-process`. Harbor tells it
  how in the prompt.

With the sandbox off (the default) `device_proof` adds no sandbox rule: it
only makes Harbor boot devices and tell the builder about them, because a
default builder already has the reach listed below.

**With `sandbox = true`, each platform is a way out of the sandbox, not a small widening:**
- `adb shell curl` reaches any host, and `adb push` and `adb pull` move files.
- `simctl openurl` reaches any host, and `simctl spawn` runs code outside the
  sandbox with host file access.
- Local binding also exposes every local service: Chrome debugging ports, a
  Docker TCP socket, databases.

Enable it only on a machine or user account where the builder may have that
reach. With `sandbox = true`, `ios` (and, through adb, `android`) lets the
builder effectively act as the user who runs Harbor on the host, so no
repository-level control bounds it. That includes rewriting the main
checkout's `.harbor/` directly. A default builder (sandbox off) can already do
all of this without `device_proof`.

A builder could also open a PR that grants itself these rules. Harbor's merge
checks are best-effort guards on its own commands. If `.harbor/` is
untracked, CODEOWNERS does not apply to it, and anything that runs as the
operator account can write it: the builder's own Bash under the default
(sandbox off), `install_command`, git hooks, and, with `sandbox = true`, the
device escapes.
The recommended setup is to track `.harbor/` and protect the base branch with
required Code Owner review (`/.harbor/ @your-org/harbor-admins` in
`.github/CODEOWNERS`). That makes a PR that touches `.harbor/` need a human.
A change that reaches `.harbor/` through rename detection may not trigger it
(not verified on GitHub). It covers only changes made through a PR: it does
not stop a default builder's unsandboxed Bash writing the main checkout's
`.harbor/`, and it does not bound the device escapes. With
a tracked `.harbor/`, Harbor's `pr-merge` refuses `--method rebase`, because
rebase merges can't be checked for `.harbor/` changes. Its default, squash, is
unaffected. The docs list the exact steps. An unknown platform fails closed. `harbor doctor` prints what is granted to any Claude
builder the project could run.

Claude Code's documentation describes these settings as macOS-only. Harbor
was not tested with them on Linux, and doctor flags a non-macOS host. Codex
builders are not changed: they already have local ports and cannot reach the
simulator. See
[Device and browser proof](docs/configurable-workflows.md#device-and-browser-proof-builder).

heartbeat_seconds: 60
poll_interval_seconds: 60
deadline_minutes: 90
disk_floor_gb: 5
hold: true

linear_project_slug: sample-project-abc123
linear_team: SAMPLE
poll_states: [Todo, In Progress, In Review, Blocked, Human Review]
dispatch_states: [Todo]
base_branch: main
worktree_root: ~/.harbor/worktrees/SampleProject
github_repository: example/SampleProject
required_checks: [CI]
bot_rework_cap: 1
```

Change heartbeat, poll interval, scope, or worktree settings in this file.
Models do not belong here: set them in `.harbor/workflow/config.toml`.
`workflow_path`, `skill`, model and fallback keys are rejected with a
migration hint.
`disk_floor_gb` is the free space, in GB, Harbor requires before it creates a
builder worktree. Every project defaults to 5 GB; raise it for a repository
with a larger install or build footprint. A non-numeric or non-positive value
is rejected at startup rather than replaced with the default, and `harbor
doctor` reports the floor next to the free space it measures. Unknown fields remain
available as skill prompt data. Harbor only parses the operational settings it
needs and keeps the delivery instructions opaque.

## Files and responsibilities

| File/module | Responsibility |
| --- | --- |
| `projects.md` | Human-editable project registry: checkout, pipeline, Linear scope, GitHub repository, and base branch. |
| `templates/pipeline.md` | Starting point for a project's scope, cadence and worktree configuration. |
| `workflows/work-pipeline/` | The work-pipeline `harbor init` copies into `<repo>/.harbor/workflow/`: skills, policy, hooks and `config.toml` models. |
| `src/harbor/first_mate_recovery.py` | First Mate monitor-and-recover: find stuck runs, validate the proposed action, record it. |
| `src/harbor/watchdog.py` | `harbor watch`: separate progress watchdog writing `watchdog.flag` events. |
| `src/harbor/cli.py` | Production composition root and `doctor`, `start`, `status`, `facts`, and `answer` commands. |
| `src/harbor/console.py` | Same-terminal prompt, slash commands, prompt-safe background output, and plain-question routing. |
| `src/harbor/supervisor.py` | Async lifecycle, polling loop, wake scheduling, background dispatch, pause/resume, merge reconciliation, and status assembly. |
| `src/harbor/db.py` | SQLite schema, migrations, WAL, idempotency, runtime custody, and durable receipts. |
| `src/harbor/digest.py` | Pure deterministic formatter shared by `/status` and First Mate prompts. |
| `src/harbor/heartbeat.py` | Configurable model-free liveness/activity events. |
| `src/harbor/first_mate.py` | Read-only ephemeral Terra question/triage invocation. |
| `src/harbor/notify.py` | Operator notifications for escalations and capped rework. |
| `src/harbor/config/projects.py` | Resolve named projects and require the live pipeline document. |
| `src/harbor/config/pipeline.py` | Parse Markdown pipeline settings and reject keys that moved to `.harbor/workflow/`. |
| `src/harbor/config/profile.py` | Parse read-only GitHub/project profile facts used by pollers and event handling. |
| `src/harbor/clients/linear.py` | Async Linear GraphQL reads plus narrow cited blocker/progress writes; rejects terminal `Done` writes. |
| `src/harbor/clients/github.py` | Async query-only GitHub GraphQL client; builds aliased PR queries. |
| `src/harbor/poll/linear_poller.py` | Poll configured Linear projects/states and normalize ticket/attachment/comment facts. |
| `src/harbor/poll/github_poller.py` | Poll only PRs attached to active tickets. |
| `src/harbor/poll/snapshot.py` | Canonical snapshot hashing and changed/unchanged detection. |
| `src/harbor/facts/ci.py` | Required-check and rollup interpretation for display/wake facts. |
| `src/harbor/facts/threads.py` | Review-thread severity, bot, outdated, path, line, and resolution facts. |
| `src/harbor/facts/remediation.py` | Deterministic environment-remediation facts/playbooks for rung 0. |
| `src/harbor/wake.py` | Model-free build/re-engagement decisions, ownership, caps, and idempotency. |
| `src/harbor/reengagement.py` | Turn changed PR/CI facts into a bounded same-session resume instruction. |
| `src/harbor/pr_events.py` | PR-created and external-comment event receipts, risk/comment handoff, and mandatory reply contract. |
| `src/harbor/unblock.py` | Rung 0 remediation, deterministic capability adapters, bounded restart retry, Terra cite-or-escalate, operator parking, and same-session resume. |
| `src/harbor/worktree.py` | Fresh `origin/main` worktrees, disk/lock safety, install, and verified-merge cleanup. |
| `src/harbor/dependencies.py` | The pre-turn reinstall: lockfile hashes in the ledger, install-output checks, credential-free install environment, builder note and blocker. |
| `src/harbor/install_sandbox.py` | The per-run macOS `sandbox-exec` profile every opted-in Harbor-side install runs in: reads limited to the worktree, system and toolchain paths, writes only to the worktree and Harbor's caches, no git metadata, keychain, LaunchServices, launchd job submission or introspection, or other processes' command lines; outbound TCP open except loopback. |
| `src/harbor/runner/base.py` | Runner lifecycle, deadlines, result normalization, liveness, and orphan handling. |
| `src/harbor/runner/codex.py` | Persistent Luna `codex exec`/`resume` in the isolated worktree. |
| `src/harbor/runner/stream.py` | JSONL event parsing and final run-result extraction. |
| `schemas/run-result.json` | Stable builder final-result contract for status, outcome, blocker, and PR identity. |
| `migrations/` | Additive schema migrations for wake, runner, re-engagement, unblock, PR feedback, and merge receipts. |

## Safety boundaries

- Only `Todo` dispatches by default; `Backlog` is excluded from the Linear
  query.
- Every builder's working directory is `~/.harbor/wt/<project>/<ticket>` (or
  configured `worktree_root`), never the operator's checkout. That names where
  it works, not an isolation boundary: see the trust-model point below.
- One live supervisor owns each project. A second `harbor start <project>` is
  refused before it can poll, reap, or dispatch, and reports the current
  owner's PID and working directory.
- A logical run ID and Codex session ID are retained for re-engagement; Harbor
  never silently creates a replacement session for a blocker.
- Terminal runs remain stopped by default. `/retry <ticket>` is the explicit
  operator boundary that converts a stale build receipt into same-session
  re-engagement; it never creates another worktree or builder conversation.
- Harbor observes GitHub and does not mutate it. Risk analysis, PR replies,
  review resolution, and merge are performed by the configured skill.
- A claimed merge is not enough to delete a worktree. Harbor first observes
  the exact PR as merged, persists a merge receipt, and only then removes the
  local worktree. Unobserved claims remain fail-closed.
- Pause stops new dispatch/resume and suspends deadlines; it does not erase
  the ledger or pretend the builder completed.
- **Trust model.** By default a Claude builder acts as the operator account:
  its Bash runs unsandboxed with only Claude's auto-mode classifier as a
  check, and it can write the main checkout, `.harbor/`, the project registry,
  Harbor's ledger and the repository's `.git` (hooks, config). Code Owner
  review on a tracked `.harbor/` only covers changes that come through a PR,
  not these direct writes. On shared machines, or wherever that matters, set
  `[builder] sandbox = true`, plus `permission_mode = "dontAsk"` if wanted.
- Harbor pre-approves Claude's editing tools for the ticket worktree (under
  `dontAsk` the only place they may edit; under `auto` the classifier decides
  other paths). With the Bash sandbox enabled, `allowed_domains` adds approved network hosts and
  `allow_tmp` grants writes to the shared temp directory.
- The project's `install_command` runs outside the builder sandbox when a
  worktree is created. With `[builder] pre_turn_install = true` it also runs
  before a builder turn when the dependency inputs changed or `node_modules`
  is missing, and on macOS every such install, the creation-time one
  included, runs in Harbor's own `sandbox-exec` install sandbox. That sandbox reads
  only the worktree, system and toolchain paths, writes only to the worktree
  and Harbor's private caches, and has no git metadata, keychain,
  LaunchServices, launchd job submission or introspection (`launchctl print`)
  or view of other processes. Its environment is an allowlist. Outbound TCP is
  open to any host, so what it can read (including registry tokens) can be
  sent out. On Linux the pre-turn reinstall is refused.
- A Claude builder with the Bash sandbox enabled can use local ports or the
  iOS Simulator when the project lists them in `[builder] device_proof`. Each of those is a
  path out of the sandbox: adb and simctl reach any host, and with `ios` the
  builder can act as the host user and edit `.harbor/` directly. Branch
  protection with Code Owner review on a tracked `.harbor/` makes PRs that
  touch it need a human, but a rename-based change may slip past it. It does
  nothing for an untracked `.harbor/`, for the device escapes, or for a
  default builder's direct writes. Harbor's own
  merge checks are best effort and refuse rebase merges when `.harbor/` is
  tracked.

## Test fixtures and external proof

The automated suite uses offline SampleProject fixtures. They never connect to
a maintainer checkout, Linear project, or GitHub repository and never affect
user configuration. Passing tests prove deterministic behavior; authorized
live canaries separately prove external Linear-to-merge operation.

"""A mock ticket lifecycle around the REAL Harbor supervisor.

Real: ``Supervisor``, ``LinearPoller``, ``GitHubPoller``, ``PREventProcessor``,
``WakeDecider``, ``UnblockLadder``, ``WorktreeDispatcher``, ``WorktreeManager``,
``CodexRunner``, the SQLite ledger, a git repository with a bare remote, and
the ``harbor workflow check --event pre_merge`` gate.

Mocked: Linear and GitHub (the in-memory ``World``), First Mate's model
(``ScriptedMate``) and the builder's model (``Builder``).  The builder is
launched as a real ``codex`` subprocess: the executable is a shim that hands
its prompt to ``Builder`` in this process and prints the reply.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import io
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from harbor.cli import _async_main as harbor_cli, build_parser
from harbor.config.profile import PipelineProfile
from harbor.config.projects import ProjectConfig
from harbor.config.workflow import load_workflow
from harbor.db import HarborDB
from harbor.linear_feedback import pending as pending_linear_feedback
from harbor.poll.github_poller import GitHubPoller
from harbor.poll.linear_poller import LinearPoller
from harbor.pr_events import PREventProcessor, risk_analysis_marker
from harbor.runner.claude import ClaudeRunner
from harbor.runner.codex import CodexRunner
from harbor.supervisor import Supervisor, WorktreeDispatcher
from harbor.unblock import UnblockLadder
from harbor.workflow_cli import execute as workflow_execute
from harbor.worktree import WorktreeManager
from workflow_support import ADVISORY_FEEDBACK, config

PROJECT = "SampleProject"
SLUG = "sample-project-abc123def456"
REPOSITORY = "example/SampleProject"
TICKET = "SAMPLE-1"
PR_URL = f"https://github.com/{REPOSITORY}/pull/1"
DELIVERY = "sample-delivery"  # the account the builder opens the PR and reviews with
MAX_ROUNDS = 3  # the delivery skill's rule: stop after three rounds and report a blocker
QUESTION = "Which greeting should the banner show?"
ANSWER = "The banner must say Welcome aboard."
SESSION = "mock-session-1"
CLAUDE_SESSION = "00000000-0000-4000-8000-00000000c1a0"  # Claude Code resumes only a UUID session

# What Harbor's instruction says, in the order to test for it.
WAKE_REASONS = (
    ("A PR was just created", "a new PR head needs a risk analysis"),
    ("<external-comment>", "a GitHub comment"),
    ("<untrusted-linear-comment>", "a Linear comment"),
    ("ci_state=", "CI finished"),
    ("Build ticket", "a new ticket"),
    (ANSWER, "First Mate's answer"),
)

SHIM = '''#!{python}
import json, os, pathlib, sys, time, uuid
box = pathlib.Path({box!r})
turn = uuid.uuid4().hex
request = {{"argv": sys.argv[1:], "prompt": sys.stdin.read(), "cwd": os.getcwd()}}
(box / (turn + ".tmp")).write_text(json.dumps(request))
(box / (turn + ".tmp")).rename(box / (turn + ".request"))
reply = box / (turn + ".reply")
deadline = time.time() + 60
while not reply.exists():
    if time.time() > deadline:
        sys.exit("mock builder got no reply")
    time.sleep(0.01)
print(json.dumps({{"type": "thread.started", "thread_id": {session!r}}}), flush=True)
result = json.loads(reply.read_text())
# A reply may carry the runner's own permission denials, as Claude Code's result event does,
# and the stream events (tool calls) printed before the result.
denials = result.pop("permission_denials", None) if isinstance(result, dict) else None
for item in (result.pop("stream_events", None) if isinstance(result, dict) else None) or ():
    print(json.dumps(item), flush=True)
event = {{"type": "result", "result": result}}
if denials is not None:
    event["permission_denials"] = denials
print(json.dumps(event), flush=True)
'''


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=Harbor Test", "-c", "user.email=t@example.com", *args],
                          cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def final(status: str, outcome: str | None, waiting_on: str | None, summary: str, *, pr: bool = False,
          blocker: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"status": status, "outcome": outcome, "waiting_on": waiting_on, "pr_url": PR_URL if pr else None,
            "summary": summary, "next_action": None, "blocker": blocker}


class World:
    """The mock Linear workspace and GitHub repository, plus a log of what happened."""

    def __init__(self, remote: Path) -> None:
        self.remote = remote
        self.issues: dict[str, dict[str, Any]] = {}
        self.pr: dict[str, Any] | None = None
        self.timeline: list[str] = []
        self._clock = datetime.now(timezone.utc)
        self._ids = 0

    def log(self, who: str, what: str) -> None:
        self.timeline.append(f"{who:<16} {what}")

    def now(self) -> str:
        # Strictly increasing, so "created after" comparisons never tie.
        self._clock = max(datetime.now(timezone.utc), self._clock + timedelta(seconds=1))
        return self._clock.isoformat(timespec="seconds").replace("+00:00", "Z")

    def later(self, seconds: int) -> None:
        """Let mock time pass.  Only timestamps written by the world move; Harbor's clock is real."""

        self._clock = max(datetime.now(timezone.utc), self._clock) + timedelta(seconds=seconds)

    def _id(self, prefix: str) -> str:
        self._ids += 1
        return f"{prefix}-{self._ids}"

    # --- what a person does ---------------------------------------------------------------
    def create_ticket(self, title: str, description: str) -> None:
        self.issues[TICKET] = {
            "id": "linear-sample-1", "identifier": TICKET, "title": title, "description": description,
            "url": f"https://linear.example/{TICKET}", "state": {"name": "Todo", "type": "unstarted"},
            "project": {"slugId": SLUG, "name": PROJECT}, "updatedAt": self.now(),
            "attachments": {"nodes": []}, "comments": {"nodes": []}, "inverseRelations": {"nodes": []},
        }
        self.log("owner", f"creates {TICKET} in Todo: {title}")

    def linear_comment(self, body: str, *, author: str = "owner", log: bool = True) -> None:
        stamp = self.now()
        comment = {"id": self._id("lc"), "body": body, "createdAt": stamp, "updatedAt": stamp,
                   "user": {"id": f"user-{author}", "name": author}}
        self.issues[TICKET]["comments"]["nodes"].append(comment)
        self.issues[TICKET]["updatedAt"] = stamp
        if log:
            self.log(author, f"comments on Linear: {body.splitlines()[0][:70]}")

    def github_comment(self, body: str, *, author: str = "sample-reviewer", association: str = "MEMBER",
                       review: bool = False, log: bool = True) -> None:
        stamp = self.now()
        node = {"id": self._id("gc"), "body": body, "createdAt": stamp, "updatedAt": stamp,
                "author": {"login": author, "__typename": "User"}, "authorAssociation": association}
        self.pr["reviews" if review else "comments"]["nodes"].append(node)
        if log:
            self.log(author, f"{'reviews' if review else 'comments on'} PR #1: {body.splitlines()[0][:70]}")

    def finish_ci(self, conclusion: str) -> None:
        self.pr["statusCheckRollup"] = {"contexts": {"nodes": [{"name": "tests", "conclusion": conclusion}]}}
        self.log("ci", f"tests finish {conclusion} at {self.pr['headRefOid'][:7]}")

    # --- what the builder does ------------------------------------------------------------
    def set_state(self, name: str, kind: str) -> None:
        self.issues[TICKET]["state"] = {"name": name, "type": kind}
        self.issues[TICKET]["updatedAt"] = self.now()

    def open_pr(self, head: str) -> None:
        self.pr = {
            "number": 1, "url": PR_URL, "title": f"{TICKET}: banner", "state": "OPEN", "merged": False,
            "mergeable": "MERGEABLE", "headRefOid": head, "baseRefOid": git(self.remote, "rev-parse", "main"),
            "body": "", "author": {"login": DELIVERY, "__typename": "User"}, "createdAt": self.now(),
            "comments": {"nodes": []}, "reviews": {"nodes": []}, "reviewThreads": {"nodes": []},
            "statusCheckRollup": {"contexts": {"nodes": []}},
        }
        self.issues[TICKET]["attachments"]["nodes"].append({"sourceType": "github", "url": PR_URL})

    def push(self, head: str) -> None:
        self.pr["headRefOid"] = head
        self.pr["statusCheckRollup"] = {"contexts": {"nodes": []}}  # CI starts again for the new head

    def write_risk(self, tier: str) -> None:
        head = self.pr["headRefOid"]
        self.pr["body"] = f"Adds the banner.\n\n## Risk Analysis\nRisk tier: {tier}\n{risk_analysis_marker(head)}\n"

    def post_verdict(self, risk: str) -> None:
        review = {"head_sha": self.pr["headRefOid"], "verdict": "approve", "proof_verified": True,
                  "feedback_digest": "d", "risk": risk, "risk_rationale": "mock reviewer"}
        # The builder posts as the delivery account, which owns the repository.
        self.github_comment(json.dumps({"review": review}), author=DELIVERY, association="OWNER", log=False)
        self.log("builder", f"posts its reviewer's verdict on PR #1: approve, risk {risk}, head {review['head_sha'][:7]}")

    def merged(self) -> bool:
        return bool(self.pr and self.pr["merged"])

    # --- the clients Harbor talks to ------------------------------------------------------
    def linear_client(self) -> type:
        world = self

        class MockLinear:
            def __init__(self, **kwargs: Any) -> None:
                pass

            async def fetch_issues(self, scope: Any, states: Any) -> list[dict[str, Any]]:
                return [copy.deepcopy(i) for i in world.issues.values() if i["state"]["name"] in set(states)]

            async def fetch_blocker_context(self, identifier: str) -> dict[str, Any]:
                return copy.deepcopy(world.issues[identifier])

            async def list_projects(self) -> list[dict[str, Any]]:
                return [{"slugId": SLUG, "name": PROJECT, "id": "project-1"}]

            async def create_comment(self, issue_id: str, body: str) -> dict[str, Any]:
                stamp = world.now()
                comment = {"id": world._id("hc"), "body": body, "createdAt": stamp, "updatedAt": stamp,
                           "user": {"id": "user-harbor", "name": "harbor"}}
                world.issues[TICKET]["comments"]["nodes"].append(comment)
                world.log("harbor", f"comments on Linear: {body.splitlines()[0][:70]}")
                return {"id": comment["id"]}

            async def close(self) -> None:
                pass

        return MockLinear

    def builder_linear_client(self) -> type:
        """The Linear transport behind the builder's ``harbor linear comment``.

        It answers ``commentCreate`` in Linear's shape, so the real command
        sees the created comment's id exactly as it would in production.
        """

        world = self

        class BuilderLinear:
            token = "mock-linear-key"

            def __init__(self, **kwargs: Any) -> None:
                pass

            async def create_comment(self, issue_id: str, body: str) -> dict[str, Any]:
                assert issue_id == TICKET, issue_id
                stamp = world.now()
                comment = {"id": world._id("lc"), "body": body, "createdAt": stamp, "updatedAt": stamp,
                           "user": {"id": "user-builder", "name": "builder"}}
                world.issues[TICKET]["comments"]["nodes"].append(comment)
                world.issues[TICKET]["updatedAt"] = stamp
                return {"success": True, "comment": {"id": comment["id"], "body": body, "createdAt": stamp}}

            async def close(self) -> None:
                pass

        return BuilderLinear

    def github_client(self) -> type:
        world = self

        class MockGitHub:
            @classmethod
            def from_profile(cls, profile: Any, **kwargs: Any) -> "MockGitHub":
                return cls()

            async def fetch_pull_requests(self, owner: str, repo: str, numbers: Any) -> dict[str, Any]:
                return {"pr_1": copy.deepcopy(world.pr)} if world.pr and 1 in numbers else {}

            async def close(self) -> None:
                pass

        return MockGitHub


class ScriptedMate:
    """First Mate's model: cites the ticket for the banner question, escalates anything else."""

    def __init__(self, world: World) -> None:
        self.world, self.prompts = world, []

    async def triage(self, prompt: str) -> str:
        self.prompts.append(prompt)
        source = re.search(r'<source id="1" citation="([^"]+)">', prompt)
        if f"Question: {QUESTION}" in prompt and source:
            # Like the real model, cite a source exactly as Harbor listed it.
            self.world.log("first mate", f"resolves the blocker, citing {source.group(1)}")
            return json.dumps({"disposition": "resolve", "answer": ANSWER, "citation": source.group(1),
                               "reason": "the ticket description states the greeting"})
        self.world.log("first mate", "escalates: no authority answers this")
        return json.dumps({"disposition": "escalate", "reason": "only the owner can decide this"})


class Builder:
    """The builder's model.  It makes real commits and asks Harbor's real merge gate."""

    def __init__(self, mock: "Mock", *, reviewer_risk: str) -> None:
        self.mock, self.world, self.reviewer_risk = mock, mock.world, reviewer_risk
        self.turns = 0
        self.rounds = 0
        self.gate_reasons: list[str] = []
        self.launches: list[list[str]] = []  # the codex argv Harbor used for each turn
        self.round_channels: list[str] = []  # which channel's feedback each round answered

    def _commit_and_push(self, worktree: Path, line: str, message: str) -> str:
        with (worktree / "banner.txt").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        git(worktree, "add", "banner.txt")
        git(worktree, "commit", "-m", message)
        git(worktree, "push", "-u", "origin", git(worktree, "branch", "--show-current"))
        return git(worktree, "rev-parse", "HEAD")

    def _feedback(self, prompt: str) -> list[tuple[str, str]]:
        """(channel, reply marker) for each piece of human feedback this turn must answer."""

        found: list[tuple[str, str]] = []
        # Its own reviewer verdict and an owner's merge request need a reply, not a fix.
        kind = "own" if '{"review":' in prompt else "merge" if "Treat this as a merge request" in prompt else "github"
        # Harbor names a marker in the instruction and again in its handoff reminder.
        for marker in dict.fromkeys(re.findall(r"<!-- harbor:reply:.*? -->", prompt)):
            found.append((kind, marker))
        # Linear feedback is acted on only when Harbor's instruction names that comment,
        # so a Harbor that stops detecting Linear comments leaves it unanswered.
        named = re.search(r'<untrusted-linear-comment>.*?\bid="([^"]+)"', prompt, re.S)
        raw = self.world.issues[TICKET]
        humans = {c["id"] for c in raw["comments"]["nodes"] if c["user"]["name"] == "owner"}
        for item in pending_linear_feedback(raw):
            if named and item["id"] == named.group(1) and item["id"] in humans:
                found.append(("linear", item["marker"]))
        return found

    async def linear_reply(self, body: str) -> None:
        """Reply on Linear the way a real builder does: ``harbor linear comment``."""

        args = build_parser().parse_args(["linear", "comment", TICKET, "--body", body])
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = await harbor_cli(args)
        assert code == 0 and err.getvalue() == "", (code, out.getvalue(), err.getvalue())

    async def turn(self, request: dict[str, Any]) -> dict[str, Any]:
        self.turns += 1
        self.launches.append(request["argv"])
        world, prompt, worktree = self.world, request["prompt"], Path(request["cwd"])
        reason = next((label for needle, label in WAKE_REASONS if needle in prompt), "continue the ticket")
        world.log("harbor", f"{'starts' if self.turns == 1 else 'resumes'} the builder: {reason}")
        if world.pr is None and (self.turns == 1 or ANSWER not in prompt):
            # Still blocked until Harbor's instruction carries the answer.
            world.set_state("In Progress", "started")
            world.log("builder", f"{'starts' if self.turns == 1 else 'continues'} {TICKET} and is blocked: {QUESTION}")
            return final("blocked", "no_pr", "none", "The ticket names two greetings.", blocker={
                "kind": "ambiguous_ac", "question": QUESTION, "options": [], "recommendation": None,
                "recommended_option_index": None, "evidence": "the title and the description differ"})
        if world.pr is None:
            head = self._commit_and_push(worktree, "Welcome aboard", f"{TICKET}: add the banner")
            world.open_pr(head)
            world.write_risk("low")
            world.set_state("In Review", "started")
            world.log("builder", f"applies the answer, pushes {head[:7]} and opens PR #1")
            world.post_verdict(self.reviewer_risk)
        for channel, marker in self._feedback(prompt):
            if channel in {"own", "merge"}:
                text = "That is this PR's own review verdict; nothing to change." if channel == "own" else "Checking the merge gate."
                world.github_comment(f"{text}\n{marker}", author=DELIVERY, association="OWNER", log=False)
                world.log("builder", f"replies on PR #1: {text}")
                continue
            if self.rounds >= MAX_ROUNDS:
                world.log("builder", f"refuses round {self.rounds + 1}: {MAX_ROUNDS} rounds are used up")
                return final("blocked", "pr_open", "human", f"{MAX_ROUNDS} review rounds are used up.", pr=True, blocker={
                    "kind": "ambiguous_ac", "question": f"PR #1 has used {MAX_ROUNDS} review rounds. Continue or stop?",
                    "options": [], "recommendation": None, "recommended_option_index": None,
                    "evidence": f"{self.rounds} fix commits were pushed for feedback"})
            self.rounds += 1
            self.round_channels.append(channel)
            head = self._commit_and_push(worktree, f"round {self.rounds}", f"{TICKET}: address feedback, round {self.rounds}")
            world.push(head)
            world.write_risk("low")
            world.log("builder", f"round {self.rounds}: fixes the {channel} feedback, pushes {head[:7]} and replies there")
            if channel == "github":
                world.github_comment(f"Fixed in {head[:7]}.\n{marker}", author=DELIVERY, association="OWNER", log=False)
            else:
                await self.linear_reply(f"Fixed in {head[:7]}.\n{marker}")
            world.post_verdict(self.reviewer_risk)
        ready, reason = await self.mock.merge_gate()
        self.gate_reasons.append(reason)
        if ready:
            git(worktree, "push", "origin", "HEAD:main")
            world.pr.update(merged=True, state="MERGED")
            world.set_state("Done", "completed")
            world.log("builder", f"merge gate ready; merges PR #1 at {world.pr['headRefOid'][:7]} and sets Done")
            return final("completed", "merged", "none", "Merged.", pr=True)
        if not world.pr["statusCheckRollup"]["contexts"]["nodes"]:
            return final("waiting", "pr_open", "ci", "Waiting for CI.", pr=True)
        world.log("builder", f"merge gate not ready ({reason}); parks for the owner")
        return final("waiting", "parked", "human", f"Not merged: {reason}", pr=True)


class Pager:
    def __init__(self, world: World) -> None:
        self.world, self.sent = world, []

    async def notify(self, message: Any) -> None:
        self.sent.append(str(message))
        self.world.log("harbor", f"pages the operator: {str(message)[:90]}")


class Mock:
    """The assembled system.  ``cycle()`` is one Harbor poll with everything it triggers."""

    def __init__(self, tmp_path: Path, monkeypatch: Any, *, reviewer_risk: str = "low", provider: str = "codex",
                 claude_settings: dict[str, Any] | None = None) -> None:
        """``provider="claude"`` launches the shim through the real ``ClaudeRunner`` argv (``claude_settings``
        sets its ``permission_mode``/``sandbox_enabled``)."""
        remote, checkout = tmp_path / "origin.git", tmp_path / "checkout"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(remote), str(checkout)], check=True, capture_output=True)
        git(checkout, "checkout", "-b", "main")
        (checkout / "README.md").write_text("sample\n", encoding="utf-8")
        git(checkout, "add", "README.md")
        git(checkout, "commit", "-m", "initial")
        git(checkout, "push", "-u", "origin", "main")
        self.remote, self.checkout = remote, checkout
        self.world = World(remote)
        self.box = tmp_path / "builder-box"
        self.box.mkdir()
        shim = tmp_path / "mock-codex"
        self.session = CLAUDE_SESSION if provider == "claude" else SESSION
        shim.write_text(SHIM.format(python=sys.executable, box=str(self.box), session=self.session))
        shim.chmod(0o755)

        # Low-risk PRs may merge without a person; nothing else may.
        workflow = config(tmp_path / "project", "autonomous", extra=ADVISORY_FEEDBACK)
        self.config = ProjectConfig(
            name=PROJECT, linear_project_slug=SLUG, repo_path=checkout, github_repository=REPOSITORY,
            required_checks=("tests",), workflow_path=str(workflow), hold_all=False,
        )
        profile = PipelineProfile.from_project(self.config)
        self.db_path = tmp_path / "harbor.db"
        self.db = db = HarborDB(self.db_path)
        linear_class, github_class = self.world.linear_client(), self.world.github_client()
        # `harbor workflow check` builds its own clients; point them at the same mock world.
        monkeypatch.setattr("harbor.clients.linear.LinearClient", linear_class)
        monkeypatch.setattr("harbor.clients.github.GitHubClient", github_class)
        # The gate fetches the PR's commits from GitHub to look for a [builder] sandbox edit.
        monkeypatch.setattr("harbor.device_proof.builder_sandbox_change", lambda *args, **kwargs: False)
        # The builder's `harbor linear comment` runs the real command against this ledger.
        monkeypatch.setattr("harbor.cli.LinearClient", self.world.builder_linear_client())
        monkeypatch.setenv("HARBOR_DB_PATH", str(self.db_path))

        linear = linear_class()
        processor = PREventProcessor(db, project=PROJECT, profile=profile)
        self.manager = WorktreeManager(checkout, root=tmp_path / "wt", repo_name=PROJECT,
                                       disk_usage=lambda _: 100.0, install_command="none")

        def factory(worktree: Any, wake: Any) -> CodexRunner:
            ticket = str(wake.ticket.get("identifier") or TICKET)
            if provider == "claude":
                runner = ClaudeRunner(getattr(worktree, "path", worktree), db=db, ticket=ticket, run_id=wake.run_id,
                                      executable=str(shim), deadline_seconds=120, model="claude-test-model")
                for key, value in (claude_settings or {}).items():
                    setattr(runner, key, value)
                return runner
            return CodexRunner(getattr(worktree, "path", worktree), db=db, ticket=ticket, run_id=wake.run_id,
                               executable=str(shim), deadline_seconds=120)

        dispatcher = WorktreeDispatcher(self.manager, factory, db=db, project=PROJECT)
        dispatcher.workflow = load_workflow(workflow)
        self.pager = Pager(self.world)
        self.supervisor = Supervisor(
            LinearPoller(linear, self.config, db=db), db=db, dispatcher=dispatcher, worktree_manager=self.manager,
            github_poller=GitHubPoller(github_class(), profile, event_processor=processor, project=PROJECT),
            pr_event_processor=processor, notifier=self.pager,
        )
        dispatcher.push_recorder = self.supervisor.record_builder_push
        processor.builder = dispatcher
        self.mate = ScriptedMate(self.world)
        ladder = UnblockLadder(
            db, linear=linear, first_mate=self.mate, notifier=self.pager.notify, resumer=self.supervisor.resume_session,
            repo_path=checkout, policy=self.config.blocker_policy, base_branch="main",
            linear_projects=self.config.linear_project_scope, github_profile=profile,
        )
        ladder.workflow_project, ladder.workflow = PROJECT, dispatcher.workflow
        self.supervisor.unblock_ladder = ladder
        self.builder = Builder(self, reviewer_risk=reviewer_risk)
        self._serving: asyncio.Task[None] | None = None

    async def merge_gate(self) -> tuple[bool, str]:
        """Run `harbor workflow check --event pre_merge` as the builder would, on its own ledger connection."""

        args = build_parser().parse_args(["workflow", "check", PROJECT, "--ticket", TICKET, "--event", "pre_merge"])
        db, out = HarborDB(self.db_path), io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                await workflow_execute(args, self.config, db)
        finally:
            db.close()
        report = json.loads(out.getvalue())
        reason = "; ".join(str(result.get("reason")) for result in report["results"])
        self.world.log("gate", f"pre_merge ready={report['ready']}: {reason}")
        return bool(report["ready"]), reason

    async def _serve_builder(self) -> None:
        while True:
            for request in sorted(self.box.glob("*.request")):
                reply = await self.builder.turn(json.loads(request.read_text()))
                request.unlink()
                request.with_suffix(".tmp").write_text(json.dumps(reply))
                request.with_suffix(".tmp").rename(request.with_suffix(".reply"))
            await asyncio.sleep(0.01)

    async def start(self) -> None:
        self._serving = asyncio.create_task(self._serve_builder())
        await self.supervisor.start(initial_poll=False)

    async def cycle(self) -> None:
        """One poll, then wait for every builder turn and recovery it started."""

        await self.supervisor.poll_once()
        for _ in range(20):
            tasks = [task for task in self.supervisor._dispatch_tasks.values() if not task.done()]
            if not tasks:
                break
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.supervisor._drain_recoveries()
        probe = self.supervisor._capability_task
        if probe is not None and not probe.done():
            await probe  # a capability-fault probe, then the resumes it scheduled
            for task in [t for t in self.supervisor._dispatch_tasks.values() if not t.done()]:
                await asyncio.gather(task, return_exceptions=True)
        if self._serving is not None and self._serving.done():
            self._serving.result()  # surface a builder failure instead of hanging

    async def stop(self) -> None:
        """Stop Harbor.  The ledger stays open for assertions; ``close()`` ends it."""

        await self.supervisor.exit()
        if self._serving is not None:
            self._serving.cancel()

    def close(self) -> None:
        self.db.close()

    # --- what a test asserts on -----------------------------------------------------------
    def run(self) -> dict[str, Any]:
        cursor = self.db.connection.execute("SELECT * FROM runs WHERE ticket=? ORDER BY started_at DESC LIMIT 1", (TICKET,))
        row = cursor.fetchone()
        return dict(zip((column[0] for column in cursor.description), row)) if row else {}

    def worktree(self) -> Path:
        return self.manager.path_for(TICKET)

    def main_log(self) -> list[str]:
        return git(self.remote, "log", "--format=%s", "main").splitlines()


__all__ = ["ANSWER", "CLAUDE_SESSION", "MAX_ROUNDS", "Mock", "QUESTION", "SESSION", "TICKET"]

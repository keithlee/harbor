"""Capability faults ([builder] capability_faults): a runner denial is a config fault, not a decision.

The end-to-end tests drive the real supervisor stack through ``lifecycle_mock``
with the real ``ClaudeRunner`` argv: the builder is a shim executable whose
stream carries the tool call and whose result event carries the runner's
``permission_denials``, exactly where Claude Code puts them.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable

import pytest

from harbor import capability_fault
from harbor.capability_fault import ALLOW_KEY
from harbor.runner.claude import ClaudeRunner
from harbor.runner.stream import parse_events, permission_denials, stopping_denials
from harbor.wake import Wake
from lifecycle_mock import CLAUDE_SESSION, TICKET, Mock, final, git
from workflow_support import ADVISORY_FEEDBACK, config as workflow_config

ON = "[builder]\ncapability_faults = true\n"
SANDBOX_KEY = "[builder] sandbox = true"
DENIED = "curl -fsS https://api.example.invalid/v1/status"
DENIAL = {"tool_name": "Bash", "tool_use_id": "toolu_01", "tool_input": {"command": DENIED}}
PROSE = "The sandbox denied permission to run curl. Should I skip the status check?"
# The Claude setting under which an unsandboxed Bash call is denied and [builder] sandbox = true allows it.
DONT_ASK = {"permission_mode": "dontAsk", "sandbox_enabled": False}


def tool_use(tool_id: str, name: str = "Bash", **tool_input: Any) -> dict[str, Any]:
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input or {"command": DENIED}}]}}


# A Claude Code ``stream-json`` turn, trimmed to the fields Harbor reads.
CLAUDE_STREAM = [
    {"type": "system", "subtype": "init", "session_id": CLAUDE_SESSION},
    tool_use("toolu_01"),
    {"type": "result", "subtype": "success", "is_error": False, "session_id": CLAUDE_SESSION,
     "permission_denials": [DENIAL],
     "structured_output": {"status": "blocked", "summary": "The status check was denied.", "outcome": "no_pr",
                           "waiting_on": "human", "pr_url": None, "next_action": None, "blocker": None}},
]


def blocked(question: str = "Should I skip the status check?", kind: str = "env_blocker") -> dict[str, Any]:
    return final("blocked", "no_pr", "human", "Blocked.", blocker={
        "kind": kind, "question": question, "options": [], "recommendation": None,
        "recommended_option_index": None, "evidence": "the command failed"})


def stream(*items: dict[str, Any]) -> list[Any]:
    return list(parse_events(json.dumps(item) for item in items))


# ---------------------------------------------------------------------------
# Classification from the runner's structured data
# ---------------------------------------------------------------------------

def test_a_denial_the_turn_ended_on_is_a_capability_fault() -> None:
    events = stream(*CLAUDE_STREAM)
    assert permission_denials(events) == (DENIAL,) and stopping_denials(events) == (DENIAL,)
    marked = {**DENIAL, ALLOW_KEY: SANDBOX_KEY}
    fault = capability_fault.classify({**CLAUDE_STREAM[-1]["structured_output"], "permission_denials": [marked]})
    assert fault is not None and [(d.target, d.config_key) for d in fault.denials] == [("curl", SANDBOX_KEY)]


def test_the_same_blocked_final_without_denials_is_not_a_fault() -> None:
    plain = copy.deepcopy(CLAUDE_STREAM)
    del plain[-1]["permission_denials"]
    assert stopping_denials(stream(*plain)) == ()
    assert capability_fault.classify(plain[-1]["structured_output"]) is None
    marked = [{**DENIAL, ALLOW_KEY: SANDBOX_KEY}]
    # Denials on a turn that did not end blocked are the builder working around them.
    assert capability_fault.classify({"status": "completed", "permission_denials": marked}) is None
    # Denials in a progress (non-terminal) event are not the runner's final report.
    assert permission_denials(stream({"type": "assistant", "permission_denials": [DENIAL]})) == ()


def test_an_incidental_denial_is_not_what_stopped_the_turn() -> None:
    later = {"type": "result", "permission_denials": [DENIAL]}
    # Worked past: a later tool call was allowed.
    assert stopping_denials(stream(tool_use("toolu_01"), tool_use("toolu_02", "Read", file_path="a"), later)) == ()
    # Not placed in the stream: not clearly the cause.
    assert stopping_denials(stream(tool_use("toolu_99"), later)) == ()
    assert stopping_denials(stream(later)) == ()
    # Retrying the denied call is still stopping on it.
    again = {"type": "result", "permission_denials": [DENIAL, {**DENIAL, "tool_use_id": "toolu_03"}]}
    assert len(stopping_denials(stream(tool_use("toolu_01"), tool_use("toolu_03"), again))) == 2
    # The builder's own question is never hidden behind a denial, whatever the stream says.
    marked = [{**DENIAL, ALLOW_KEY: SANDBOX_KEY}]
    for kind in ("product_decision", "ambiguous_ac", "conflicting_instruction"):
        assert capability_fault.classify({**blocked(kind=kind), "permission_denials": marked}) is None
    # A denial no setting allows is not a config fault.
    assert capability_fault.classify({**blocked(), "permission_denials": [{**DENIAL, ALLOW_KEY: None}]}) is None


def runner(tmp_path: Path, mode: str, sandbox: bool) -> ClaudeRunner:
    item = ClaudeRunner(tmp_path, model="claude-test-model", executable="claude")
    item.permission_mode, item.sandbox_enabled = mode, sandbox
    return item


@pytest.mark.parametrize("mode", ["auto", "dontAsk"])
@pytest.mark.parametrize("sandbox", [False, True])
@pytest.mark.parametrize("tool,tool_input", [
    ("Bash", {"command": "ls"}), ("Edit", {"file_path": "/etc/hosts"}), ("Write", {"file_path": "/tmp/out.txt"}),
    ("Read", {"file_path": "/etc/hosts"}), ("WebFetch", {"url": "https://example.invalid/"}),
])
def test_a_key_is_named_only_when_the_runners_own_settings_would_allow_the_call(
        tmp_path, mode, sandbox, tool, tool_input) -> None:
    claude = runner(tmp_path, mode, sandbox)
    current = capability_fault.launch_settings(claude.command("", run_id="x"))
    assert (current["permission_mode"], current["sandbox"]) == (mode, sandbox)
    key = capability_fault.allowing_key({"tool_name": tool, "tool_input": tool_input}, current,
                                        claude.capability_fixes())
    # Only sandboxed Bash is auto-approved (autoAllowBashIfSandboxed); nothing Harbor sets allows the rest.
    assert key == (SANDBOX_KEY if tool == "Bash" and not sandbox else None)
    if key:
        variant = runner(tmp_path, mode, True)
        settings = json.loads(variant.command("", run_id="x")[variant.command("", run_id="x").index("--settings") + 1])
        assert settings["sandbox"]["enabled"] and settings["sandbox"]["autoAllowBashIfSandboxed"]


SECRETS = [
    ("GH_TOKEN=ghp_LEAKMEabcdefghijklmnopqrstuvwxyz01 gh api /user", "gh", "LEAKME"),
    ("export LINEAR_API_KEY=lin_api_SECRETVALUE123 && harbor x", "export", "SECRETVALUE"),
    ("curl -u admin:hunter2 https://api.example.invalid/", "curl", "hunter2"),
    ("curl -H 'X-Auth: sk-ant-SECRETVALUE' https://api.example.invalid/", "curl", "SECRETVALUE"),
    ("gh auth login --with-token ghp_LEAKMEabcdefghijklmnopqrstuvwxyz01", "gh", "LEAKME"),
    ("curl https://api.example.invalid/?access_token=SECRETVALUE9", "curl", "SECRETVALUE"),
    ("aws configure set aws_secret_access_key SECRETVALUE9", "aws", "SECRETVALUE"),
    ("https://user:pw@example.invalid/x", "a shell command", "pw@"),
]


# ---------------------------------------------------------------------------
# The real supervisor stack
# ---------------------------------------------------------------------------

class ScriptedBuilder:
    """The builder model: ``script(ticket, turn number, prompt, cwd)`` returns its reply."""

    def __init__(self, mock: Mock, script: Callable[[str, int, str, Path], dict[str, Any]]) -> None:
        self.mock, self.script = mock, script
        self.launches: list[tuple[str, list[str]]] = []

    async def turn(self, request: dict[str, Any]) -> dict[str, Any]:
        ticket = re.findall(r"SAMPLE-\d+", request["cwd"])[-1]
        self.launches.append((ticket, request["argv"]))
        count = sum(1 for name, _ in self.launches if name == ticket)
        if count == 1:
            self.mock.world.issues[ticket]["state"] = {"name": "In Progress", "type": "started"}
        return self.script(ticket, count, request["prompt"], Path(request["cwd"]))

    def turns(self, ticket: str) -> list[list[str]]:
        return [argv for name, argv in self.launches if name == ticket]


def add_ticket(mock: Mock, identifier: str) -> None:
    issue = copy.deepcopy(mock.world.issues[TICKET])
    issue.update(id=f"linear-{identifier.lower()}", identifier=identifier, title=f"{identifier} work",
                 url=f"https://linear.example/{identifier}", state={"name": "Todo", "type": "unstarted"})
    issue["comments"] = {"nodes": []}
    issue["attachments"] = {"nodes": []}
    mock.world.issues[identifier] = issue


def package_bytes(mock: Mock) -> dict[str, str]:
    package = Path(mock.config.workflow_path).parent
    return {str(p.relative_to(package)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(package.rglob("*")) if p.is_file()}


class Spies:
    def __init__(self, monkeypatch, mock: Mock) -> None:
        import harbor.unblock as unblock
        self.protected: list[Any] = []
        self.ladder: list[Any] = []
        for name in ("touches_protected_paths", "_mentions_protected_path"):
            real = getattr(unblock, name)

            def spy(*args, _real=real, **kwargs):
                self.protected.append(args)
                return _real(*args, **kwargs)
            monkeypatch.setattr(unblock, name, spy)
        ladder = mock.supervisor.unblock_ladder
        real_handle = ladder.handle

        async def handle(*args, **kwargs):
            self.ladder.append(args)
            return await real_handle(*args, **kwargs)
        monkeypatch.setattr(ladder, "handle", handle)


@pytest.fixture
def harbor_mock(tmp_path, monkeypatch):
    mocks: list[Mock] = []

    def make(extra: str = ON, *, script=None, prober=None, settings: dict[str, Any] | None = None) -> Mock:
        base = tmp_path / f"m{len(mocks)}"
        base.mkdir()
        mock = Mock(base, monkeypatch, provider="claude", claude_settings=DONT_ASK if settings is None else settings)
        if extra:
            workflow_config(Path(mock.config.workflow_path).parents[2], "autonomous", extra=ADVISORY_FEEDBACK + extra)
        mock.builder = ScriptedBuilder(mock, script)
        mock.probes = []

        async def default_prober(config, workflow):
            mock.probes.append(workflow.digest)
            return True
        mock.supervisor.capability_prober = prober or default_prober
        mocks.append(mock)
        return mock

    yield make
    for mock in mocks:
        mock.close()


def run(mock: Mock, scenario) -> None:
    async def go() -> None:
        await mock.start()
        try:
            await scenario()
        finally:
            await mock.stop()
    asyncio.run(go())


def denied_turn(reply: dict[str, Any], denial: dict[str, Any] = DENIAL) -> dict[str, Any]:
    """A turn whose last tool call the runner denied."""
    return {**reply, "stream_events": [tool_use(denial["tool_use_id"], **denial["tool_input"])],
            "permission_denials": [denial]}


def denying_script(ticket: str, count: int, prompt: str, cwd: Path) -> dict[str, Any]:
    if ticket == TICKET and count == 1:
        return denied_turn(blocked())
    if ticket == TICKET:
        return final("waiting", None, "ci", "Reran the status check; waiting for CI.")
    return final("waiting", None, "ci", f"{ticket} started.")


def events(mock: Mock) -> list[str]:
    return [row[0] for row in mock.db.connection.execute(
        "SELECT event_type FROM events WHERE event_type LIKE 'capability_fault.%' ORDER BY id")]


async def create(mock: Mock) -> None:
    mock.world.create_ticket("Add a status check", "Call the status endpoint.")
    await mock.cycle()


def test_a_capability_fault_calls_neither_first_mate_nor_the_protected_path_check(harbor_mock, monkeypatch) -> None:
    mock = harbor_mock(script=denying_script)
    spies = Spies(monkeypatch, mock)
    run(mock, lambda: create(mock))
    assert mock.builder.turns(TICKET), "the builder ran"
    assert mock.mate.prompts == [] and spies.ladder == [] and spies.protected == []
    assert mock.db.escalations() == [], "no per-ticket escalation"
    assert events(mock) == [capability_fault.PARKED]
    [notice] = mock.pager.sent
    assert "Bash command `curl`" in notice and SANDBOX_KEY in notice, notice


def test_a_prose_only_permission_claim_goes_to_normal_triage(harbor_mock) -> None:
    mock = harbor_mock(script=lambda ticket, count, prompt, cwd: blocked(PROSE))
    run(mock, lambda: create(mock))
    assert len(mock.mate.prompts) == 1 and PROSE in mock.mate.prompts[0], "First Mate triaged it"
    assert [row["question"] for row in mock.db.escalations()] == [PROSE]
    assert events(mock) == [] and mock.probes == []


def protected_script(ticket: str, count: int, prompt: str, cwd: Path) -> dict[str, Any]:
    (cwd / "protected").mkdir(exist_ok=True)
    (cwd / "protected" / "schema.sql").write_text("-- change\n", encoding="utf-8")
    git(cwd, "add", "protected/schema.sql")
    git(cwd, "commit", "-m", "touch a protected path")
    return blocked("Which column type should the new field use?")


INCIDENTAL = {"tool_name": "Bash", "tool_use_id": "toolu_09", "tool_input": {"command": "ls /Users/someone/Library"}}
WORKED_PAST = [tool_use("toolu_09", command="ls /Users/someone/Library"), tool_use("toolu_10", "Read", file_path="a")]


@pytest.mark.parametrize("extra,turn", [
    ("", lambda reply: reply),
    (ON, lambda reply: reply),
    # An unrelated denial, not placed in the stream (the review's reproduction).
    (ON, lambda reply: {**reply, "permission_denials": [INCIDENTAL]}),
    # A denial the builder worked past before asking.
    (ON, lambda reply: {**reply, "stream_events": WORKED_PAST, "permission_denials": [INCIDENTAL]}),
    # The question is a product decision, even though the turn ended on a denial.
    (ON, lambda reply: denied_turn({**reply, "blocker": {**reply["blocker"], "kind": "product_decision"}}, INCIDENTAL)),
], ids=["off", "on", "on-incidental-denial", "on-worked-past", "on-product-decision-kind"])
def test_a_product_question_on_a_protected_path_still_escalates(harbor_mock, extra, turn) -> None:
    mock = harbor_mock(extra, script=lambda *args: turn(protected_script(*args)))
    mock.supervisor.unblock_ladder.protected_paths = ("protected/**",)

    async def scenario() -> None:
        mock.world.create_ticket("Add a field", "Add a field.")
        await mock.cycle()
        await mock.cycle()

    run(mock, scenario)
    [row] = mock.db.escalations()
    assert (row["rung_resolved"], row["status"]) == (2, "open"), row
    assert row["question"] == "Which column type should the new field use?" and "protected" in (row["reason"] or "")
    assert mock.mate.prompts == [] and len(mock.pager.sent) == 1 and events(mock) == []
    assert not any("paused" in text for text in mock.pager.sent)


@pytest.mark.parametrize("settings,tool_input,tool", [
    ({"permission_mode": "dontAsk", "sandbox_enabled": True}, {"command": DENIED}, "Bash"),  # already sandboxed
    (DONT_ASK, {"file_path": "/etc/hosts", "old_string": "a", "new_string": "b"}, "Edit"),  # outside the worktree
    ({"permission_mode": "auto", "sandbox_enabled": True}, {"command": DENIED}, "Bash"),
])
def test_a_denial_no_setting_allows_goes_to_normal_triage(harbor_mock, settings, tool_input, tool) -> None:
    denial = {"tool_name": tool, "tool_use_id": "toolu_01", "tool_input": tool_input}
    mock = harbor_mock(script=lambda ticket, count, prompt, cwd: {
        **blocked(), "stream_events": [tool_use("toolu_01", tool, **tool_input)], "permission_denials": [denial]},
        settings=settings)
    run(mock, lambda: create(mock))
    assert len(mock.mate.prompts) == 1 and mock.db.escalations(), "triaged as today"
    assert events(mock) == [] and not mock.supervisor._capability_paused()


def handle(mock: Mock, ticket: str, run_id: str, command: str) -> Any:
    denial = {"tool_name": "Bash", "tool_use_id": "toolu_x", "tool_input": {"command": command}, ALLOW_KEY: SANDBOX_KEY}
    result = {**blocked(), "permission_denials": [denial], "run_id": run_id}
    return mock.supervisor._handle_runner_result(
        Wake(ticket={"identifier": ticket, "id": f"linear-{ticket.lower()}"}, action="build", resume=run_id), result)


def test_three_tickets_with_the_same_denial_post_exactly_one_notice(harbor_mock) -> None:
    mock = harbor_mock(script=denying_script)

    async def scenario() -> None:
        for n in (1, 2, 3):
            await handle(mock, f"SAMPLE-{n}", f"run-{n}", DENIED)
            # A restarted Harbor forgets its in-process notice keys; the ledger still dedupes.
            mock.supervisor._operator_notices.clear()
        await handle(mock, "SAMPLE-4", "run-4", "wget https://example.invalid/")  # a different denial

    run(mock, scenario)
    assert len(mock.pager.sent) == 2, mock.pager.sent
    first, second = mock.pager.sent
    assert "`curl`" in first and SANDBOX_KEY in first and "SAMPLE-1" in first, first
    assert "`wget`" in second, second
    parks = capability_fault.open_parks(mock.db.connection, mock.supervisor.project)
    assert [p["ticket"] for p in parks] == ["SAMPLE-1", "SAMPLE-2", "SAMPLE-3", "SAMPLE-4"]
    assert mock.mate.prompts == [] and mock.db.escalations() == []


@pytest.mark.parametrize("command,shown,secret", SECRETS, ids=[s[1] + str(i) for i, s in enumerate(SECRETS)])
def test_no_part_of_the_command_but_its_executable_is_stored_or_sent(harbor_mock, command, shown, secret) -> None:
    mock = harbor_mock(script=denying_script)
    run(mock, lambda: handle(mock, TICKET, "run-1", command))
    ledger = "\n".join(mock.db.connection.iterdump())
    [notice] = mock.pager.sent
    assert secret not in ledger and secret not in notice, (notice, command)
    assert f"`{shown}`" in notice and json.dumps(shown) in ledger


def edit_config(mock: Mock) -> None:
    """The operator allows the denial by editing their workflow copy (Harbor never does)."""
    path = Path(mock.config.workflow_path)
    path.write_text(path.read_text().replace("capability_faults = true", "capability_faults = true\nallow_tmp = true"))


def test_denial_pauses_dispatch_until_the_config_changes_then_probes_and_resumes_the_same_session(harbor_mock) -> None:
    mock = harbor_mock(script=denying_script)
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        mock.world.create_ticket("Add a status check", "Call the status endpoint.")
        before = package_bytes(mock)
        await mock.cycle()
        assert mock.supervisor._capability_paused()
        add_ticket(mock, "SAMPLE-2")
        await mock.cycle()
        await mock.cycle()
        seen["paused_turns"] = (len(mock.builder.turns(TICKET)), len(mock.builder.turns("SAMPLE-2")))
        seen["paused_probes"] = list(mock.probes)
        assert package_bytes(mock) == before, "Harbor wrote to the config"
        edit_config(mock)
        edited = package_bytes(mock)
        await mock.cycle()  # probe passes; the parked run resumes
        seen["resumed_turns"] = len(mock.builder.turns(TICKET))
        seen["sample2_while_resuming"] = len(mock.builder.turns("SAMPLE-2"))
        await mock.cycle()  # dispatch is open again
        await mock.cycle()
        assert package_bytes(mock) == edited, "Harbor wrote to the config"

    run(mock, scenario)
    assert seen["paused_turns"] == (1, 0), "nothing was dispatched while paused"
    assert seen["paused_probes"] == [], "an unchanged config is never probed"
    assert len(mock.probes) == 1, "one probe for one config change"
    assert seen["resumed_turns"] == 2 and seen["sample2_while_resuming"] == 0
    first, resumed = mock.builder.turns(TICKET)
    assert "--resume" not in first and resumed[resumed.index("--resume") + 1] == CLAUDE_SESSION, resumed
    runs = mock.db.connection.execute("SELECT DISTINCT id, session_id FROM runs WHERE ticket=?", (TICKET,)).fetchall()
    assert len(runs) == 1 and runs[0][1] == CLAUDE_SESSION, "the same run and session resumed"
    assert mock.builder.turns("SAMPLE-2"), "dispatch resumed for the project"
    assert events(mock) == [capability_fault.PARKED, capability_fault.PROBE, capability_fault.CLEARED]
    assert len(mock.pager.sent) == 1 and mock.mate.prompts == []


def test_a_failed_probe_after_the_change_keeps_the_project_paused(harbor_mock) -> None:
    calls: list[str] = []

    async def failing(config, workflow) -> bool:
        calls.append(workflow.digest)
        return False
    mock = harbor_mock(script=denying_script, prober=failing)

    async def scenario() -> None:
        await create(mock)
        add_ticket(mock, "SAMPLE-2")
        edit_config(mock)
        for _ in range(3):
            await mock.cycle()

    run(mock, scenario)
    assert len(calls) == 1, "the failed config is not probed again on every poll"
    assert len(mock.builder.turns(TICKET)) == 1 and mock.builder.turns("SAMPLE-2") == []
    assert mock.supervisor._capability_paused()
    assert any("builder probe failed" in text for text in mock.pager.sent), mock.pager.sent
    assert events(mock) == [capability_fault.PARKED, capability_fault.PROBE]


def slow_probe(state: dict[str, Any], seconds: float = 0.3):
    async def probe(config, workflow) -> bool:
        state["started"] = state.get("started", 0) + 1
        await asyncio.sleep(seconds)
        state["finished"] = True
        return True
    return probe


def test_stop_cancels_a_running_probe_and_nothing_resumes_afterwards(harbor_mock) -> None:
    state: dict[str, Any] = {}
    mock = harbor_mock(script=denying_script, prober=slow_probe(state, seconds=30))

    async def go() -> None:
        await mock.start()
        await create(mock)
        edit_config(mock)
        await mock.supervisor.poll_once()  # starts the probe without waiting for it
        task = mock.supervisor._capability_task
        await mock.supervisor.stop()
        state["cancelled_by_stop"] = task.cancelled()
        await asyncio.sleep(0.3)
        await mock.stop()

    asyncio.run(go())
    assert state == {"started": 1, "cancelled_by_stop": True}, state
    assert len(mock.builder.turns(TICKET)) == 1, "a builder resumed after stop()"
    assert events(mock) == [capability_fault.PARKED]


def test_an_operator_pause_during_the_probe_resumes_nothing_until_harbor_resumes(harbor_mock) -> None:
    state: dict[str, Any] = {}
    mock = harbor_mock(script=denying_script, prober=slow_probe(state))

    async def scenario() -> None:
        await create(mock)
        edit_config(mock)
        await mock.supervisor.poll_once()
        task = mock.supervisor._capability_task
        await mock.supervisor.pause("operator")
        await task
        await asyncio.sleep(0.1)
        state["turns_while_paused"] = len(mock.builder.turns(TICKET))
        state["paused_events"] = events(mock)
        await mock.supervisor.resume()  # polls: the same config is probed again, then the run resumes
        await mock.cycle()

    run(mock, scenario)
    assert state["turns_while_paused"] == 1 and state["paused_events"] == [capability_fault.PARKED], state
    assert state["started"] == 2 and len(mock.builder.turns(TICKET)) == 2


# Every other dispatch path stays closed while the project is paused.

@pytest.mark.parametrize("path", ["_process_pr_events", "_retry_stopped_builders", "_monitor_blocked", "drain"])
def test_no_other_dispatch_path_runs_while_paused(harbor_mock, monkeypatch, path) -> None:
    mock = harbor_mock(script=denying_script)
    calls: list[Any] = []
    if path == "drain":
        import harbor.answer_queue as answer_queue
        monkeypatch.setattr(answer_queue, "drain", lambda supervisor: calls.append(supervisor))
    else:
        real = getattr(mock.supervisor, path)

        async def spy(*args, **kwargs):
            calls.append(args)
            return await real(*args, **kwargs)
        monkeypatch.setattr(mock.supervisor, path, spy)

    async def scenario() -> None:
        await create(mock)
        # A PR on the parked ticket gives the poll PR facts (and so PR events to offer).
        mock.world.open_pr(git(mock.remote, "rev-parse", "main"))
        mock.world.github_comment("Please also log the status.")
        calls.clear()
        await mock.cycle()
        await mock.cycle()

    run(mock, scenario)
    assert mock.supervisor._capability_paused() and calls == [], (path, calls)


def test_a_restart_while_paused_retries_no_deterministic_blocker(harbor_mock, monkeypatch) -> None:
    mock = harbor_mock(script=denying_script)
    spies = Spies(monkeypatch, mock)
    monkeypatch.setattr(mock.supervisor.unblock_ladder, "can_retry_deterministically", lambda *args: True)

    async def scenario() -> None:
        await create(mock)
        assert await mock.supervisor._retry_deterministic_blockers() == []

    run(mock, scenario)
    assert spies.ladder == [] and mock.mate.prompts == []


def test_first_mates_recovery_monitor_never_picks_up_a_parked_fault(harbor_mock) -> None:
    # recheck_minutes = 0: the monitor would look at a blocked run on the very next poll.
    mock = harbor_mock(ON + "[first_mate]\nrecheck_minutes = 0\n", script=denying_script)

    async def scenario() -> None:
        await create(mock)
        for _ in range(3):
            await mock.cycle()

    run(mock, scenario)
    assert mock.mate.prompts == [] and mock.db.escalations() == [] and len(mock.builder.turns(TICKET)) == 1


def test_the_default_prober_is_the_builder_probe(harbor_mock, monkeypatch) -> None:
    from harbor.probe import Check, ProbeReport
    called: list[Any] = []

    async def run_probe(config, **kwargs):
        called.append(config)
        return ProbeReport("claude", [Check("launch", True), Check("edit", False, "read-only", "fix it")])
    monkeypatch.setattr("harbor.probe.run_probe", run_probe)
    mock = harbor_mock(script=denying_script)
    mock.supervisor.capability_prober = None

    async def scenario() -> None:
        await create(mock)
        edit_config(mock)
        await mock.cycle()

    run(mock, scenario)
    assert called == [mock.supervisor.poller.config]
    assert any("Probe edit: FAILED" in text for text in mock.pager.sent), mock.pager.sent
    assert mock.supervisor._capability_paused()


def outcome(mock: Mock) -> dict[str, Any]:
    keep = ("ticket", "kind", "question", "rung_resolved", "status", "reason", "citation", "answer")
    return {
        "escalations": [{k: row[k] for k in keep} for row in mock.db.escalations()],
        "mate": len(mock.mate.prompts),
        "pager": mock.pager.sent,
        "turns": len(mock.builder.launches),
        "events": events(mock),
    }


def test_with_the_feature_off_a_denial_is_handled_exactly_as_today(harbor_mock) -> None:
    results = []
    for denials in (False, True):
        mock = harbor_mock("", script=lambda *args, d=denials: denied_turn(blocked()) if d else blocked())

        async def scenario(mock=mock) -> None:
            await create(mock)
            await mock.cycle()
        run(mock, scenario)
        results.append(outcome(mock))
    today, with_denials = results
    assert today == with_denials
    assert today["mate"] == 1 and today["escalations"] and today["events"] == []


def test_the_setting_must_be_a_boolean(tmp_path) -> None:
    from harbor.config.workflow import load_workflow
    with pytest.raises(ValueError, match="builder.capability_faults must be true or false"):
        load_workflow(workflow_config(tmp_path, extra='[builder]\ncapability_faults = "yes"\n'))


def test_doctor_reports_the_setting(tmp_path, monkeypatch) -> None:
    from test_builder_probe import Project, RecordingLinear, _doctor
    monkeypatch.setattr("harbor.cli.LinearClient", RecordingLinear)
    _, out = _doctor(Project(tmp_path / "off", monkeypatch), probe=False)
    assert "Capability faults: off (" in out, out
    _, out = _doctor(Project(tmp_path / "claude", monkeypatch, provider="claude", workflow=ON), probe=False)
    assert "Capability faults: on ([builder] capability_faults = true)" in out, out
    _, out = _doctor(Project(tmp_path / "codex", monkeypatch, workflow=ON), probe=False)
    assert "Capability faults: on but inactive for codex builders" in out, out

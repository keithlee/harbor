"""Capability faults ([builder] capability_faults): a runner denial is a config fault, not a decision.

The end-to-end tests drive the real supervisor stack through ``lifecycle_mock``:
the builder is a shim executable whose result event can carry the runner's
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
from harbor.runner.base import RunResult
from harbor.runner.stream import parse_events, permission_denials
from harbor.wake import Wake
from lifecycle_mock import SESSION, TICKET, Mock, final, git
from workflow_support import ADVISORY_FEEDBACK, config as workflow_config

ON = "[builder]\ncapability_faults = true\n"
DENIED = "curl -fsS https://api.example.invalid/v1/status"
DENIAL = {"tool_name": "Bash", "tool_use_id": "toolu_01", "tool_input": {"command": DENIED}}
PROSE = "The sandbox denied permission to run curl. Should I skip the status check?"

# A Claude Code ``stream-json`` result event, trimmed to the fields Harbor reads.
CLAUDE_STREAM = [
    {"type": "system", "subtype": "init", "session_id": "00000000-0000-4000-8000-000000000001"},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "toolu_01", "name": "Bash",
                                                   "input": {"command": DENIED}}]}},
    {"type": "result", "subtype": "success", "is_error": False, "session_id": "00000000-0000-4000-8000-000000000001",
     "permission_denials": [DENIAL],
     "structured_output": {"status": "blocked", "summary": "The status check was denied.", "outcome": "no_pr",
                           "waiting_on": "human", "pr_url": None, "next_action": None, "blocker": None}},
]


def blocked(question: str = "Should I skip the status check?") -> dict[str, Any]:
    return final("blocked", "no_pr", "human", "Blocked.", blocker={
        "kind": "env_blocker", "question": question, "options": [], "recommendation": None,
        "recommended_option_index": None, "evidence": "the command failed"})


# ---------------------------------------------------------------------------
# Classification from the runner's structured data
# ---------------------------------------------------------------------------

def test_a_stream_with_permission_denials_is_a_capability_fault() -> None:
    events = list(parse_events(json.dumps(item) for item in CLAUDE_STREAM))
    denials = permission_denials(events)
    assert denials == (DENIAL,)
    result = RunResult.from_payload(CLAUDE_STREAM[-1]["structured_output"], run_id="run-1")
    result = RunResult(**{**result.__dict__, "permission_denials": denials})
    fault = capability_fault.classify(result.as_dict(include_metadata=True))
    assert fault is not None and [d.target for d in fault.denials] == [DENIED]
    assert fault.denials[0].config_key == "[builder] permission_mode"
    # Metadata only: the builder's persisted final JSON is unchanged.
    assert "permission_denials" not in json.loads(result.final_json)


def test_the_same_blocked_final_without_denials_is_not_a_fault() -> None:
    stream = copy.deepcopy(CLAUDE_STREAM)
    del stream[-1]["permission_denials"]
    events = list(parse_events(json.dumps(item) for item in stream))
    assert permission_denials(events) == ()
    assert capability_fault.classify(stream[-1]["structured_output"]) is None
    # Denials on a turn that did not end blocked are the builder working around them.
    assert capability_fault.classify({"status": "completed", "permission_denials": [DENIAL]}) is None
    # Denials in a progress (non-terminal) event are not the runner's final report.
    progress = [{"type": "assistant", "permission_denials": [DENIAL]}]
    assert permission_denials(parse_events(json.dumps(item) for item in progress)) == ()


def test_each_kind_of_denial_names_what_was_denied_and_its_config_key() -> None:
    cases = {
        "tmp": {"tool_name": "Write", "tool_input": {"file_path": "/private/tmp/out.txt"}},
        "path": {"tool_name": "Edit", "tool_input": {"file_path": "/etc/hosts"}},
        "host": {"tool_name": "WebFetch", "tool_input": {"url": "https://docs.example.invalid/page"}},
        "tool": {"tool_name": "mcp__other__thing", "tool_input": {}},
        "secret": {"tool_name": "Bash", "tool_input": {"command": "curl -H 'Authorization: Bearer abc123' "
                                                                  "https://user:pw@example.invalid/?token=abc123"}},
    }
    found = {name: capability_fault.denial(item) for name, item in cases.items()}
    assert (found["tmp"].kind, found["tmp"].config_key) == ("path", "[builder] allow_tmp")
    assert (found["path"].kind, found["path"].config_key) == ("path", "[builder] permission_mode")
    assert (found["host"].kind, found["host"].target, found["host"].config_key) == (
        "host", "docs.example.invalid", "[builder] allowed_domains")
    assert (found["tool"].kind, found["tool"].target) == ("tool", "mcp__other__thing")
    assert "abc123" not in found["secret"].target and "pw@" not in found["secret"].target, found["secret"].target


# ---------------------------------------------------------------------------
# The real supervisor stack
# ---------------------------------------------------------------------------

class ScriptedBuilder:
    """The builder model: ``script(ticket, turn number, prompt)`` returns its reply."""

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

    def make(extra: str = ON, *, script=None, prober=None) -> Mock:
        base = tmp_path / f"m{len(mocks)}"
        base.mkdir()
        mock = Mock(base, monkeypatch)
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


def denying_script(ticket: str, count: int, prompt: str, cwd: Path) -> dict[str, Any]:
    if ticket == TICKET and count == 1:
        return {**blocked(), "permission_denials": [DENIAL]}
    if ticket == TICKET:
        return final("waiting", None, "ci", "Reran the status check; waiting for CI.")
    return final("waiting", None, "ci", f"{ticket} started.")


def events(mock: Mock) -> list[str]:
    return [row[0] for row in mock.db.connection.execute(
        "SELECT event_type FROM events WHERE event_type LIKE 'capability_fault.%' ORDER BY id")]


def test_a_capability_fault_calls_neither_first_mate_nor_the_protected_path_check(harbor_mock, monkeypatch) -> None:
    mock = harbor_mock(script=denying_script)
    spies = Spies(monkeypatch, mock)

    async def scenario() -> None:
        mock.world.create_ticket("Add a status check", "Call the status endpoint.")
        await mock.cycle()

    run(mock, scenario)
    assert mock.builder.turns(TICKET), "the builder ran"
    assert mock.mate.prompts == [] and spies.ladder == [] and spies.protected == []
    assert mock.db.escalations() == [], "no per-ticket escalation"
    assert events(mock) == [capability_fault.PARKED]
    [notice] = mock.pager.sent
    assert DENIED[:40] in notice and "[builder] permission_mode" in notice, notice


def test_a_prose_only_permission_claim_goes_to_normal_triage(harbor_mock) -> None:
    mock = harbor_mock(script=lambda ticket, count, prompt, cwd: blocked(PROSE))

    async def scenario() -> None:
        mock.world.create_ticket("Add a status check", "Call the status endpoint.")
        await mock.cycle()

    run(mock, scenario)
    assert len(mock.mate.prompts) == 1 and PROSE in mock.mate.prompts[0], "First Mate triaged it"
    assert [row["question"] for row in mock.db.escalations()] == [PROSE]
    assert events(mock) == [] and mock.probes == []


def test_three_tickets_with_the_same_denial_post_exactly_one_notice(harbor_mock) -> None:
    mock = harbor_mock(script=denying_script)

    async def scenario() -> None:
        for n in (1, 2, 3):
            ticket = {"identifier": f"SAMPLE-{n}", "id": f"linear-sample-{n}"}
            result = {**blocked(), "permission_denials": [DENIAL], "run_id": f"run-{n}"}
            await mock.supervisor._handle_runner_result(Wake(ticket=ticket, action="build", resume=f"run-{n}"), result)
            # A restarted Harbor forgets its in-process notice keys; the ledger still dedupes.
            mock.supervisor._operator_notices.clear()
        # A different denial is a different fault, with its own notice.
        other = {**blocked(), "permission_denials": [{"tool_name": "WebFetch", "tool_input": {
            "url": "https://docs.example.invalid/x"}}], "run_id": "run-4"}
        await mock.supervisor._handle_runner_result(
            Wake(ticket={"identifier": "SAMPLE-4"}, action="build", resume="run-4"), other)

    run(mock, scenario)
    assert len(mock.pager.sent) == 2, mock.pager.sent
    first, second = mock.pager.sent
    assert f"`{DENIED}`" in first and "[builder] permission_mode" in first and "SAMPLE-1" in first, first
    assert "docs.example.invalid" in second and "[builder] allowed_domains" in second, second
    parks = capability_fault.open_parks(mock.db.connection, mock.supervisor.project)
    assert [p["ticket"] for p in parks] == ["SAMPLE-1", "SAMPLE-2", "SAMPLE-3", "SAMPLE-4"]
    assert mock.mate.prompts == [] and mock.db.escalations() == []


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
    assert first[:2] != ["exec", "resume"] and resumed[:3] == ["exec", "resume", SESSION], resumed
    runs = mock.db.connection.execute("SELECT DISTINCT id, session_id FROM runs WHERE ticket=?", (TICKET,)).fetchall()
    assert len(runs) == 1 and runs[0][1] == SESSION, "the same run and session resumed"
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
        mock.world.create_ticket("Add a status check", "Call the status endpoint.")
        await mock.cycle()
        add_ticket(mock, "SAMPLE-2")
        edit_config(mock)
        await mock.cycle()
        await mock.cycle()
        await mock.cycle()

    run(mock, scenario)
    assert len(calls) == 1, "the failed config is not probed again on every poll"
    assert len(mock.builder.turns(TICKET)) == 1 and mock.builder.turns("SAMPLE-2") == []
    assert mock.supervisor._capability_paused()
    assert any("builder probe failed" in text for text in mock.pager.sent), mock.pager.sent
    assert events(mock) == [capability_fault.PARKED, capability_fault.PROBE]


def test_the_default_prober_is_the_builder_probe(harbor_mock, monkeypatch) -> None:
    from harbor.probe import Check, ProbeReport
    called: list[Any] = []

    async def run_probe(config, **kwargs):
        called.append(config)
        return ProbeReport("codex", [Check("launch", True), Check("edit", False, "read-only", "fix it")])
    monkeypatch.setattr("harbor.probe.run_probe", run_probe)
    mock = harbor_mock(script=denying_script)
    mock.supervisor.capability_prober = None

    async def scenario() -> None:
        mock.world.create_ticket("Add a status check", "Call the status endpoint.")
        await mock.cycle()
        edit_config(mock)
        await mock.cycle()

    run(mock, scenario)
    assert called == [mock.supervisor.poller.config]
    assert any("Probe edit: FAILED" in text for text in mock.pager.sent), mock.pager.sent
    assert mock.supervisor._capability_paused()


def protected_script(ticket: str, count: int, prompt: str, cwd: Path) -> dict[str, Any]:
    (cwd / "protected").mkdir(exist_ok=True)
    (cwd / "protected" / "schema.sql").write_text("-- change\n", encoding="utf-8")
    git(cwd, "add", "protected/schema.sql")
    git(cwd, "commit", "-m", "touch a protected path")
    return blocked("Which column type should the new field use?")


@pytest.mark.parametrize("extra", ["", ON])
def test_a_product_question_on_a_protected_path_still_escalates(harbor_mock, extra) -> None:
    mock = harbor_mock(extra, script=protected_script)
    mock.supervisor.unblock_ladder.protected_paths = ("protected/**",)

    async def scenario() -> None:
        mock.world.create_ticket("Add a field", "Add a field.")
        await mock.cycle()

    run(mock, scenario)
    [row] = mock.db.escalations()
    assert (row["rung_resolved"], row["status"]) == (2, "open"), row
    assert "protected" in (row["reason"] or ""), row
    assert mock.mate.prompts == [] and len(mock.pager.sent) == 1 and events(mock) == []


def outcome(mock: Mock) -> dict[str, Any]:
    keep = ("ticket", "kind", "question", "rung_resolved", "status", "reason", "citation", "answer")
    return {
        "escalations": [{k: row[k] for k in keep} for row in mock.db.escalations()],
        "mate": len(mock.mate.prompts),
        "pager": mock.pager.sent,
        "turns": [argv[:2] for _, argv in mock.builder.launches],
        "events": events(mock),
    }


def test_with_the_feature_off_a_denial_is_handled_exactly_as_today(harbor_mock) -> None:
    def script(denials: bool):
        def reply(ticket: str, count: int, prompt: str, cwd: Path) -> dict[str, Any]:
            return {**blocked(), **({"permission_denials": [DENIAL]} if denials else {})}
        return reply

    results = []
    for denials in (False, True):
        mock = harbor_mock("", script=script(denials))

        async def scenario(mock=mock) -> None:
            mock.world.create_ticket("Add a status check", "Call the status endpoint.")
            await mock.cycle()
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

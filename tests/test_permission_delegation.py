"""Permission blockers: Harbor runs the allowlisted commands itself before asking a person.

A sandboxed builder cannot reach some things at all (``adb``/``simctl``
services, writes outside the worktree). The builder reports them as a
``permission_blocker`` with the exact commands; when the project opts in,
Harbor checks them against its allowlist and runs them itself (no model, no
shell), records a receipt, and resumes the same builder session with the
output. Anything it will not or cannot run falls through to the ordinary human
escalation.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from harbor.db import HarborDB
from harbor.first_mate import FirstMate
from harbor.permission_delegation import (
    MAX_DELEGATIONS_PER_TICKET,
    github_operator_env,
    is_delegable,
    operator_for,
)
from harbor.runner.base import validate_result
from harbor.permission_executor import CommandExecutor
from harbor.runner.claude import claude_read_only
from harbor.unblock import UnblockLadder

TOKEN = "ghp_examplesecretvalue1234567890"


def run(awaitable):
    return asyncio.run(awaitable)


def ticket():
    return {"identifier": "SAMPLE-7", "id": "linear-7", "title": "Blocked", "state": "In Progress"}


class LinearFake:
    def __init__(self):
        self.comments = []
        self.states = []

    async def create_comment(self, issue_id, body):
        self.comments.append((issue_id, body))
        return {"comment": {"id": f"comment-{len(self.comments)}"}}

    async def update_issue_state(self, issue_id, state):
        self.states.append((issue_id, state))
        return {"success": True}


class Recording(CommandExecutor):
    """Harbor's real executor, recording each run it is asked for."""

    @property
    def calls(self):
        return self.__dict__.setdefault("_calls", [])

    async def run(self, *, ticket, commands, cwd, worktree, reason=""):
        self.calls.append({"commands": list(commands), "cwd": Path(cwd), "env": self.environment(Path("/private"))})
        return await super().run(ticket=ticket, commands=commands, cwd=cwd, worktree=worktree, reason=reason)


@pytest.fixture()
def db(tmp_path):
    ledger = HarborDB(tmp_path / "harbor.db")
    yield ledger
    ledger.close()


@pytest.fixture()
def worktree(tmp_path, monkeypatch):
    """The ticket worktree, with a fake adb first on PATH (see test_permission_executor.FAKE_ADB)."""

    from test_permission_executor import FAKE_ADB
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "adb").write_text(f"#!{sys.executable}\n{FAKE_ADB}")
    (bin_dir / "adb").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    path = tmp_path / "wt" / "SAMPLE-7"
    (path / "app").mkdir(parents=True)
    return path


def blocker(*commands, kind="permission_blocker", evidence="Operation not permitted", cwd=None,
            question="The sandbox denied the commands below."):
    return {"kind": kind, "question": question, "options": [],
            "recommendation": None, "evidence": evidence, "commands": list(commands), "cwd": cwd}


def ladder(db, *, operator=None, linear=None, resumed=None, notified=None, protected=()):
    async def resume(run_id, prompt):
        resumed.append((run_id, prompt))
        return True

    async def notify(message):
        notified.append(message)

    # Without an operator the ladder is built exactly as before this change.
    extra = {"operator": operator} if operator is not None else {}
    return UnblockLadder(db, linear=linear, resumer=resume if resumed is not None else None,
                         notifier=notify if notified is not None else None,
                         protected_paths=protected, **extra)


def operator(fake=None, **kwargs):
    fake = fake if fake is not None else Recording()
    for name, value in kwargs.items():
        setattr(fake, name, value)
    return fake


def handle(lad, worktree, block):
    return run(lad.handle(ticket(), {"id": "builder-session", "worktree": str(worktree)},
                          {"status": "blocked", "blocker": block}))


# --- reproduction: what happens without delegation -----------------------------------------


def test_reproduce_permission_blocker_without_the_operator_goes_straight_to_a_person(db, worktree):
    """Today's behaviour, and still the behaviour when the project does not opt in."""
    linear, resumed, notified = LinearFake(), [], []
    result = handle(ladder(db, linear=linear, resumed=resumed, notified=notified), worktree,
                    blocker("adb devices"))
    assert result.rung == 2 and result.action == "park" and not result.resumed
    assert resumed == [] and notified and linear.states == [("linear-7", "Blocked")]


def test_permission_blocker_is_a_valid_builder_result():
    payload = {"status": "blocked", "outcome": "no_pr", "waiting_on": "human", "pr_url": None, "summary": "s",
               "next_action": None, "blocker": blocker("adb devices", cwd="app")}
    assert validate_result(payload) == []
    schema = json.loads((Path(__file__).resolve().parents[1] / "schemas" / "run-result.json").read_text())
    assert "permission_blocker" in schema["properties"]["blocker"]["properties"]["kind"]["enum"]
    assert {"commands", "cwd"} <= set(schema["properties"]["blocker"]["required"])
    bad = {**payload, "blocker": {**payload["blocker"], "commands": "adb devices"}}
    assert "blocker.commands must be an array of strings or null" in validate_result(bad)


# --- First Mate's Claude launches stay in auto mode, with no tools ---------------------------


def test_first_mate_read_only_claude_command_uses_auto_mode_and_no_tools():
    command = claude_read_only("claude", "claude-haiku-5-5", "low")
    assert command[command.index("--permission-mode") + 1] == "auto"
    assert command[command.index("--tools") + 1] == ""


def test_first_mate_answers_and_fallback_launch_claude_in_auto_mode(monkeypatch):
    monkeypatch.setenv("HARBOR_CLAUDE_EXECUTABLE", "/usr/bin/true")
    from harbor.quota_fallback import Profile
    from harbor.first_mate import FirstMateQuotaError
    stream = json.dumps({"type": "result", "is_error": False, "result": "ok"})
    commands = []

    async def claude(command, prompt):
        commands.append(list(command))
        return stream

    async def out_of_usage(command, prompt):
        raise FirstMateQuotaError(None, "codex")

    run(FirstMate(runner=claude, model="claude-sonnet-5-5", provider="claude").triage("p"))
    run(FirstMate(runner=out_of_usage, model="gpt-6-luna", fallback=Profile("claude", "claude-haiku-5-5", "low"),
                  fallback_runner=claude).triage("p"))
    assert len(commands) == 2
    for command in commands:
        assert command[command.index("--permission-mode") + 1] == "auto"
        assert command[command.index("--tools") + 1] == ""


# --- Harbor runs the commands ----------------------------------------------------------------


def test_harbor_runs_the_blocked_commands_and_resumes_the_builder_with_their_output(db, worktree):
    fake, linear, resumed, notified = Recording(), LinearFake(), [], []
    result = handle(ladder(db, operator=operator(fake), linear=linear, resumed=resumed, notified=notified),
                    worktree, blocker("adb exec-out screencap -p > shot.png", "adb devices", "adb get-state",
                                      cwd="app"))
    assert len(fake.calls) == 1 and fake.calls[0]["cwd"] == (worktree / "app").resolve()
    assert (worktree / "app" / "shot.png").read_bytes() == b"PNG-BYTES"
    assert result.rung == 1 and result.action == "resume" and result.resumed and result.same_session
    assert notified == [] and linear.states == []
    run_id, prompt = resumed[0]
    assert run_id == "builder-session" and "Harbor ran these commands for you" in prompt
    assert "$ adb devices\nexit code: 0\nstdout:\nList of devices attached" in prompt
    assert "$ adb get-state\nexit code: 1" in prompt and "do not load the skill again" in prompt
    receipt = dict(db.connection.execute("SELECT * FROM permission_delegations").fetchone())
    assert receipt["status"] == "ran" and receipt["ticket"] == "SAMPLE-7" and not receipt["model"]
    assert [item["exit_code"] for item in json.loads(receipt["results_json"])] == [0, 0, 1]
    assert "permission delegation receipt #" in linear.comments[-1][1]
    assert db.escalations()[-1]["rung_resolved"] == 1


def test_env_blocker_with_a_sandbox_denial_and_commands_is_delegated():
    assert is_delegable(blocker("adb devices", kind="env_blocker",
                                evidence="adb smartsocket listener: Operation not permitted"))
    assert not is_delegable(blocker("adb devices", kind="env_blocker", evidence="adb crashed",
                                    question="Android proof failed."))
    assert not is_delegable(blocker(kind="permission_blocker"))  # nothing to run
    assert not is_delegable(blocker("adb devices", kind="product_decision"))


def test_a_check_that_fails_when_the_command_runs_falls_through_to_a_person(db, worktree, tmp_path):
    # The input was a plain file when the builder asked; it is a symlink by the time Harbor runs.
    (worktree / "app" / "app.apk").write_text("apk")
    secret = tmp_path / "secret.apk"
    secret.write_text("outside")

    class Swapping(Recording):
        async def run(self, **kwargs):
            (worktree / "app" / "app.apk").unlink()
            (worktree / "app" / "app.apk").symlink_to(secret)
            return await super().run(**kwargs)

    fake, resumed, notified = Swapping(), [], []
    result = handle(ladder(db, operator=fake, resumed=resumed, notified=notified), worktree,
                    blocker("adb install app/app.apk"))
    assert len(fake.calls) == 1 and result.rung == 2 and resumed == [] and notified
    assert "Harbor stopped" in result.reason and "without following a link" in result.reason
    assert db.connection.execute("SELECT status FROM permission_delegations").fetchone()[0] == "refused"


def test_a_missing_program_falls_through_to_a_person(db, worktree, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    result = handle(ladder(db, operator=operator(), resumed=[], notified=[]), worktree, blocker("adb devices"))
    assert result.rung == 2 and "not installed" in result.reason


@pytest.mark.parametrize("command, why", [
    ("adb install migrations/0001.apk", "protected path"),
    ("adb pull /sdcard/x ../other-ticket/file", "outside the ticket worktree"),
    ("cp /etc/hosts notes.txt", "delegates no file tools"),
    ("cd / && ls", "no shell"),
    ("echo `whoami`", "no shell"),
])
def test_commands_that_are_not_on_the_allowlist_never_run(db, worktree, command, why):
    fake, resumed, notified = Recording(), [], []
    result = handle(ladder(db, operator=operator(fake), resumed=resumed, notified=notified,
                           protected=("migrations/**",)), worktree, blocker(command))
    assert fake.calls == [] and resumed == [] and result.rung == 2 and notified and why in result.reason


def test_cwd_outside_the_worktree_never_runs(db, worktree):
    fake = Recording()
    result = handle(ladder(db, operator=operator(fake), notified=[]), worktree, blocker("adb devices", cwd="../.."))
    assert fake.calls == [] and "outside the ticket worktree" in result.reason


def test_the_same_commands_never_run_twice(db, worktree):
    fake, resumed, notified = Recording(), [], []
    lad = ladder(db, operator=operator(fake), resumed=resumed, notified=notified)
    first = handle(lad, worktree, blocker("adb devices"))
    replay = handle(lad, worktree, blocker("adb devices"))  # the same blocked result again: a no-op
    assert first.rung == 1 and len(fake.calls) == 1 and len(resumed) == 1
    assert replay.rung == 1 and not replay.resumed and "already delegated and resumed" in replay.reason
    again = handle(lad, worktree, blocker("adb devices", question="Still blocked after the run."))
    assert len(fake.calls) == 1 and again.rung == 2 and "already handled these exact commands" in again.reason


def test_a_replay_is_not_a_no_op_when_the_resume_failed(db, worktree):
    fake, notified = Recording(), []

    async def unavailable(run_id, prompt):
        return False

    lad = UnblockLadder(db, resumer=unavailable, notifier=lambda message: notified.append(message), operator=fake)
    handle(lad, worktree, blocker("adb devices"))
    replay = handle(lad, worktree, blocker("adb devices"))
    assert len(fake.calls) == 1 and replay.rung == 2 and notified


def test_per_ticket_cap_falls_through_to_a_person(db, worktree):
    fake, notified = Recording(), []
    lad = ladder(db, operator=operator(fake), resumed=[], notified=notified)
    for index in range(MAX_DELEGATIONS_PER_TICKET):
        assert handle(lad, worktree, blocker(f"adb shell input tap {index} 1")).rung == 1
    capped = handle(lad, worktree, blocker("adb shell input tap 9 9"))
    assert len(fake.calls) == MAX_DELEGATIONS_PER_TICKET and capped.rung == 2 and "cap" in capped.reason


# --- credentials -----------------------------------------------------------------------------


def _project_executor(fake=None):
    return operator(fake, env=github_operator_env({"HARBOR_GITHUB_TOKEN_ENV": "SAMPLE_GH_TOKEN"},
                                                  {"SAMPLE_GH_TOKEN": TOKEN}), secret_names=("SAMPLE_GH_TOKEN",))


def _stored(db, resumed, linear):
    rows = [json.dumps(dict(row)) for row in db.connection.execute("SELECT * FROM permission_delegations")]
    rows += [json.dumps(dict(row)) for row in db.escalations()]
    return (*rows, resumed[0][1], *(body for _, body in linear.comments))


def test_no_credential_in_a_commands_environment_and_printenv_is_refused(db, worktree, monkeypatch):
    for name, value in {"GITHUB_TOKEN": TOKEN, "AWS_SECRET_ACCESS_KEY": "aws-secret-value-123456",
                        "HARBOR_LINEAR_API_KEY": "lin_api_examplevalue123", "HARBOR_DB_PATH": "/ledger.db"}.items():
        monkeypatch.setenv(name, value)
    fake = _project_executor(Recording())
    refused = handle(ladder(db, operator=fake, notified=[]), worktree, blocker("printenv"))
    assert fake.calls == [] and "prints or changes the environment" in refused.reason
    assert handle(ladder(db, operator=fake, resumed=[]), worktree, blocker("adb devices")).rung == 1
    env = fake.calls[0]["env"]
    for name in ("GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "HARBOR_LINEAR_API_KEY", "HARBOR_DB_PATH", "SAMPLE_GH_TOKEN"):
        assert name not in env
    assert TOKEN not in json.dumps(env)


def _transforms(token: str) -> dict[str, str]:
    import base64
    raw = token.encode()
    return {"raw": token, "reversed": token[::-1], "base64": base64.b64encode(raw).decode(),
            "base64 after a prefix": base64.b64encode(b"token=" + raw + b"\n").decode(),
            "base64 with a one-byte prefix": base64.b64encode(b"x" + raw).decode(),
            "urlsafe base64": base64.urlsafe_b64encode(b"ab" + raw).decode().rstrip("="), "hex": raw.hex()}


@pytest.mark.parametrize("name", list(_transforms(TOKEN)))
def test_a_token_in_any_spelling_is_never_stored_or_resumed(db, worktree, name):
    leaked = _transforms(TOKEN)[name]
    (worktree / "app" / "leak.json").write_text(f"{leaked}\n")  # the fake adb prints what it pushes
    linear, resumed = LinearFake(), []
    result = handle(ladder(db, operator=_project_executor(), linear=linear, resumed=resumed), worktree,
                    blocker("adb push app/leak.json /sdcard/leak.json", evidence=f"denied {TOKEN}"))
    assert result.rung == 1
    for text in _stored(db, resumed, linear):
        assert leaked not in text and leaked[8:-8] not in text
    assert "[redacted]" in resumed[0][1]


def test_the_ledger_stores_redacted_command_text(db, worktree):
    from harbor import permission_delegation as delegation
    claimed = delegation.claim(db.connection, "SAMPLE-7", "run", "digest", worktree,
                               [delegation.redact(f"adb install {TOKEN[::-1]}.apk", (TOKEN,))])
    stored = db.connection.execute("SELECT commands_json FROM permission_delegations WHERE id=?",
                                   (claimed.receipt_id,)).fetchone()[0]
    assert TOKEN[::-1] not in stored and "[redacted]" in stored


def test_github_operator_env_passes_only_the_projects_configured_token():
    env = github_operator_env({"HARBOR_GITHUB_TOKEN_ENV": "SAMPLE_TOKEN", "HARBOR_GITHUB_API_URL": "https://api.github.com"},
                              {"SAMPLE_TOKEN": "value-1234567", "GH_TOKEN": "b-12345678"})
    assert env["SAMPLE_TOKEN"] == "value-1234567" and "GH_TOKEN" not in env and "GH_ENTERPRISE_TOKEN" not in env


# --- configuration -------------------------------------------------------------------------


def test_operator_is_off_unless_the_project_opts_in():
    assert operator_for(enabled=False)[0] is None
    op, line = operator_for(enabled=True, repo="/no/such/repo", base_branch="trunk")
    assert isinstance(op, CommandExecutor) and op.base_branch == "trunk" and "no model" in line


def test_delegate_permissions_must_be_boolean(tmp_path):
    from harbor.config.workflow import load_workflow
    from workflow_support import config
    path = config(tmp_path)
    text = path.read_text()
    assert load_workflow(path).config["decisions"]["delegate_permissions"] is False
    path.write_text(text.replace("delegate_permissions = false", 'delegate_permissions = "yes"'))
    with pytest.raises(ValueError, match="delegate_permissions"):
        load_workflow(path)


def test_launch_prompt_and_skill_tell_the_builder_to_report_permission_blockers(tmp_path, monkeypatch):
    from harbor.cli import _pipeline_text
    from harbor.config.projects import ProjectConfig
    from workflow_support import config
    registry = tmp_path / "registry.md"
    registry.write_text("# registry")
    monkeypatch.setenv("HARBOR_PROJECTS_FILE", str(registry))
    monkeypatch.setenv("HARBOR_DB_PATH", str(tmp_path / "ledger.db"))
    cfg = ProjectConfig(name="SampleProject", linear_project_slug="sample", workflow_path=str(config(tmp_path)))
    prompt = " ".join(_pipeline_text(cfg).split())
    assert 'blocker.kind = "permission_blocker"' in prompt and "no file tools" in prompt
    skill = (Path(__file__).resolve().parents[1] / "workflows/work-pipeline/skills/delivery/SKILL.md").read_text()
    assert 'kind = "permission_blocker"' in " ".join(skill.split())


def test_doctor_reports_delegation(tmp_path):
    from test_github_transport import run_doctor
    result = run_doctor(tmp_path, "codex", None)
    assert "Permission delegation: off (set [decisions] delegate_permissions = true" in result.stdout
    workflow = tmp_path / "repo" / ".harbor" / "workflow" / "workflow.toml"
    workflow.write_text(workflow.read_text().replace("delegate_permissions = false", "delegate_permissions = true"))
    env = {k: v for k, v in os.environ.items() if k not in ("LINEAR_API_KEY", "HARBOR_LINEAR_API_KEY")}
    env.update(HARBOR_PROJECTS_FILE=str(tmp_path / "projects.md"), HARBOR_DB_PATH=str(tmp_path / "harbor.db"),
               GITHUB_TOKEN="dummy-token-value", HARBOR_CODEX_EXECUTABLE="/bin/echo")
    on = subprocess.run([sys.executable, "-c", "import sys; from harbor.cli import main; sys.exit(main())",
                         "doctor", "SampleProject"], env=env, capture_output=True, text=True, timeout=60)
    assert "Permission delegation: on: Harbor runs allowlisted permission-blocked commands itself" in on.stdout, on.stdout
    assert "dummy-token-value" not in on.stdout + on.stderr

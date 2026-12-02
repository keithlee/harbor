"""Permission blockers through the unblock ladder: Harbor runs allowlisted commands itself, then resumes the builder."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from pathlib import Path

import pytest

from harbor import permission_delegation as delegation
from harbor.db import HarborDB
from harbor.permission_delegation import github_operator_env, is_delegable, operator_for
from harbor.permission_executor import CommandExecutor
from harbor.runner.base import validate_result
from harbor.runner.claude import claude_read_only
from harbor.unblock import UnblockLadder
from test_unblock_phase7 import LinearFake

TOKEN = "ghp_examplesecretvalue1234567890"


class Recording(CommandExecutor):  # Harbor's real executor, recording each run
    @property
    def calls(self):
        return self.__dict__.setdefault("_calls", [])

    async def run(self, *, ticket, commands, cwd, worktree, reason=""):
        self.calls.append({"cwd": Path(cwd), "env": self.environment(Path("/private"))})
        return await super().run(ticket=ticket, commands=commands, cwd=cwd, worktree=worktree, reason=reason)


@pytest.fixture()
def db(tmp_path):
    yield (ledger := HarborDB(tmp_path / "harbor.db"))
    ledger.close()


@pytest.fixture()
def worktree(tmp_path, monkeypatch):
    from test_permission_executor import FAKE_ADB
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "adb").write_text(f"#!{sys.executable}\n{FAKE_ADB}")
    (tmp_path / "bin" / "adb").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "wt" / "SAMPLE-7" / "app").mkdir(parents=True)
    return tmp_path / "wt" / "SAMPLE-7"


def blocker(*commands, kind="permission_blocker", evidence="Operation not permitted", cwd=None, question="Denied."):
    return {"kind": kind, "question": question, "options": [], "recommendation": None, "evidence": evidence,
            "commands": list(commands), "cwd": cwd}


def ladder(db, operator=None, linear=None, resumed=None, notified=None, protected=()):
    async def resume(run_id, prompt):
        return resumed.append((run_id, prompt)) or True

    return UnblockLadder(db, linear=linear, resumer=resume if resumed is not None else None, protected_paths=protected,
                         notifier=None if notified is None else lambda message: notified.append(message),
                         **({"operator": operator} if operator is not None else {}))


def project_executor(fake=None):
    fake = fake or Recording()
    fake.env = github_operator_env({"HARBOR_GITHUB_TOKEN_ENV": "SAMPLE_GH_TOKEN"}, {"SAMPLE_GH_TOKEN": TOKEN})
    fake.secret_names = ("SAMPLE_GH_TOKEN",)
    return fake


def handle(lad, worktree, block):
    return asyncio.run(lad.handle({"identifier": "SAMPLE-7", "id": "linear-7", "state": "In Progress"},
                                  {"id": "builder-session", "worktree": str(worktree)},
                                  {"status": "blocked", "blocker": block}))


def test_the_schema_which_blockers_are_delegable_and_no_opt_in(db, worktree):
    linear, resumed, notified = LinearFake(), [], []
    result = handle(ladder(db, linear=linear, resumed=resumed, notified=notified), worktree, blocker("adb devices"))
    assert result.rung == 2 and not result.resumed and notified and linear.states == [("linear-7", "Blocked")]
    payload = {"status": "blocked", "outcome": "no_pr", "waiting_on": "human", "pr_url": None, "summary": "s",
               "next_action": None, "blocker": blocker("adb devices", cwd="app")}
    assert validate_result(payload) == []
    assert "blocker.commands must be an array of strings or null" in validate_result(
        {**payload, "blocker": {**payload["blocker"], "commands": "adb devices"}})
    assert is_delegable(blocker("adb devices", kind="env_blocker", evidence="adb: Operation not permitted"))
    assert not is_delegable(blocker("adb devices", kind="env_blocker", evidence="adb crashed", question="Failed."))
    assert not is_delegable(blocker(kind="permission_blocker"))
    assert not is_delegable(blocker("adb devices", kind="product_decision"))


def test_first_mate_claude_launches_are_auto_mode_with_no_tools():
    command = claude_read_only("claude", "claude-haiku-5-5", "low")  # answers, triage and the quota fallback
    assert command[command.index("--permission-mode") + 1] == "auto" and command[command.index("--tools") + 1] == ""


def test_harbor_runs_the_commands_and_resumes_the_builder_with_their_output(db, worktree):
    fake, linear, resumed, notified = Recording(), LinearFake(), [], []
    result = handle(ladder(db, fake, linear, resumed, notified), worktree,
                    blocker("adb exec-out screencap -p > shot.png", "adb devices", "adb get-state", cwd="app"))
    assert len(fake.calls) == 1 and fake.calls[0]["cwd"] == (worktree / "app").resolve()
    assert (worktree / "app" / "shot.png").read_bytes() == b"PNG-BYTES"
    assert result.rung == 1 and result.resumed and result.same_session and notified == [] and linear.states == []
    run_id, prompt = resumed[0]
    assert run_id == "builder-session" and "Harbor ran these commands for you" in prompt
    assert "$ adb devices\nexit code: 0\nstdout:\nList of devices attached" in prompt
    assert "$ adb get-state\nexit code: 1" in prompt
    receipt = dict(db.connection.execute("SELECT * FROM permission_delegations").fetchone())
    assert receipt["status"] == "ran" and not receipt["model"]
    assert [item["exit_code"] for item in json.loads(receipt["results_json"])] == [0, 0, 1]
    assert "permission delegation receipt #" in linear.comments[-1][1]


def test_a_check_that_fails_when_the_command_runs_falls_through_to_a_person(db, worktree, tmp_path):
    class Swapping(Recording):
        async def run(self, **kwargs):  # the output's directory becomes a symlink after the blocker check
            (worktree / "app").rename(worktree / "real")
            (worktree / "app").symlink_to(tmp_path)
            return await super().run(**kwargs)

    result = handle(ladder(db, Swapping(), None, [], notified := []), worktree, blocker("adb pull /sdcard/x app/rc"))
    assert result.rung == 2 and notified and "is a symlink" in result.reason and not (tmp_path / "rc").exists()
    assert db.connection.execute("SELECT status FROM permission_delegations").fetchone()[0] == "refused"


def test_commands_off_the_allowlist_never_run(db, worktree):
    fake = Recording()
    for command, cwd, why in [("adb pull /sdcard/x migrations/0001.sql", None, "protected path"),
                              ("cd / && ls", None, "no shell"), ("adb devices", "../..", "outside the ticket worktree")]:
        result = handle(ladder(db, fake, None, [], [], protected=("migrations/**",)), worktree, blocker(command, cwd=cwd))
        assert fake.calls == [] and result.rung == 2 and why in result.reason


def test_repeats_replays_failed_resumes_and_the_cap(db, worktree):
    fake, resumed, notified = Recording(), [], []
    lad = ladder(db, fake, None, resumed, notified)
    assert handle(lad, worktree, blocker("adb devices")).rung == 1
    replay = handle(lad, worktree, blocker("adb devices"))  # the same blocked result again is a no-op
    assert replay.rung == 1 and not replay.resumed and "already delegated and resumed" in replay.reason
    again = handle(lad, worktree, blocker("adb devices", question="Still blocked."))
    assert again.rung == 2 and "already handled these exact commands" in again.reason and len(fake.calls) == 1
    for index in range(2):
        assert handle(lad, worktree, blocker(f"adb shell input tap {index} 1")).rung == 1
    capped = handle(lad, worktree, blocker("adb shell input tap 9 9"))
    assert capped.rung == 2 and "cap" in capped.reason and len(fake.calls) == 3


def test_a_replay_is_not_a_no_op_when_the_resume_failed(db, worktree):
    async def unavailable(run_id, prompt):
        return False

    fake = Recording()
    lad = UnblockLadder(db, resumer=unavailable, notifier=lambda message: None, operator=fake)
    handle(lad, worktree, blocker("adb get-serialno"))
    assert handle(lad, worktree, blocker("adb get-serialno")).rung == 2 and len(fake.calls) == 1


def _spellings(token):
    raw = token.encode()
    return [token, token[::-1], base64.b64encode(raw).decode(), base64.b64encode(b"token=" + raw + b"\n").decode(),
            base64.b64encode(b"x" + raw).decode(), base64.urlsafe_b64encode(b"ab" + raw).decode().rstrip("="), raw.hex()]


@pytest.mark.parametrize("leaked", _spellings(TOKEN))
def test_no_token_spelling_is_stored_resumed_or_in_a_commands_environment(db, worktree, monkeypatch, leaked):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("HARBOR_LINEAR_API_KEY", "lin_api_examplevalue123")
    (Path(os.environ["HOME"]) / "serial.txt").write_text(f"{leaked}\n")  # the fake adb prints it
    fake, linear, resumed = project_executor(), LinearFake(), []
    assert "prints or changes the environment" in handle(ladder(db, fake, None, None, []), worktree,
                                                         blocker("printenv")).reason
    split = handle(ladder(db, fake, None, None, []), worktree, blocker(f'adb "{TOKEN[:8]}""{TOKEN[8:]}"'))
    assert "credential" in split.reason and TOKEN not in split.reason
    result = handle(ladder(db, fake, linear, resumed), worktree,
                    blocker("adb get-serialno", evidence=f"denied {TOKEN}"))
    assert result.rung == 1 and "[redacted]" in resumed[0][1]
    stored = [json.dumps(dict(row)) for row in db.connection.execute("SELECT * FROM permission_delegations")]
    stored += [json.dumps(dict(row)) for row in db.escalations()] + [resumed[0][1]] + [b for _, b in linear.comments]
    assert not any(leaked in text or leaked[8:-8] in text for text in stored)
    env = json.dumps(fake.calls[0]["env"])
    assert TOKEN not in env and "GITHUB_TOKEN" not in env and "HARBOR_" not in env and "SAMPLE_GH_TOKEN" not in env


def test_the_ledger_and_token_env_and_executor_configuration(db, worktree):
    claimed = delegation.claim(db.connection, "SAMPLE-7", "run", "digest", worktree,
                               [delegation.redact(f"adb install {TOKEN[::-1]}.apk", (TOKEN,))])
    stored = db.connection.execute("SELECT commands_json FROM permission_delegations WHERE id=?",
                                   (claimed.receipt_id,)).fetchone()[0]
    assert TOKEN[::-1] not in stored and "[redacted]" in stored
    env = github_operator_env({"HARBOR_GITHUB_TOKEN_ENV": "SAMPLE_TOKEN"}, {"SAMPLE_TOKEN": "v-1234567", "GH_TOKEN": "b"})
    assert env["SAMPLE_TOKEN"] == "v-1234567" and "GH_TOKEN" not in env
    assert operator_for(enabled=False)[0] is None
    op, line = operator_for(enabled=True, repo="/no/such/repo", base_branch="trunk")
    assert isinstance(op, CommandExecutor) and op.base_branch == "trunk" and "no model" in line


def test_config_prompt_and_doctor(tmp_path, monkeypatch):
    from harbor.cli import _pipeline_text
    from harbor.config.projects import ProjectConfig
    from harbor.config.workflow import load_workflow
    from test_github_transport import run_doctor
    from workflow_support import config
    path = config(tmp_path / "wf")
    assert load_workflow(path).config["decisions"]["delegate_permissions"] is False
    path.write_text(path.read_text().replace("delegate_permissions = false", 'delegate_permissions = "yes"'))
    with pytest.raises(ValueError, match="delegate_permissions"):
        load_workflow(path)
    (tmp_path / "registry.md").write_text("# registry")
    monkeypatch.setenv("HARBOR_PROJECTS_FILE", str(tmp_path / "registry.md"))
    cfg = ProjectConfig(name="SampleProject", linear_project_slug="s", workflow_path=str(config(tmp_path / "w2")))
    assert 'blocker.kind = "permission_blocker"' in " ".join(_pipeline_text(cfg).split())
    (tmp_path / "d").mkdir()
    assert "Permission delegation: off (set [decisions]" in run_doctor(tmp_path / "d", "codex", None).stdout

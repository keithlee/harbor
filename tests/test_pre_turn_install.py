"""Harbor reinstalls a worktree's dependencies outside the sandbox before each turn.

Regression for HAN-94: a sandboxed Claude builder merged main (which added a
dependency) and ran ``CI=true pnpm install --frozen-lockfile`` itself. pnpm
deleted node_modules and the sandbox refused to write it back
(``ERR_PNPM_EPERM: reflink to .../resolve_tmp_13868_2/.gitmodules, Operation
not permitted``), leaving the worktree unrunnable. Harbor now runs the
project's install_command before the turn whenever the dependency inputs
changed or node_modules is missing, and tells the builder not to install.

These tests check when and how Harbor installs, with a pass-through
isolation so they run on any host. The macOS install sandbox itself, and what
it stops builder-written install code from doing, is proven against real npm
and pnpm in test_pre_turn_install_scripts.py.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from harbor import dependencies
from harbor.dependencies import install_environment, pre_turn_installer, prepare_dependencies, record
from harbor.runner.base import BaseRunner, apply_phase4_migration
from harbor.runner.claude import ClaudeRunner
from harbor.runner.codex import CodexRunner

EPERM = ("ERR_PNPM_EPERM  EPERM: operation not permitted, copyfile '/store/v10/files/fd/d8e7' -> "
         "'node_modules/.pnpm/dep@1.0.0/node_modules/dep_tmp_23614/.gitmodules'")
SECRETS = {
    "GITHUB_TOKEN": "ghp-harbor", "GH_TOKEN": "gho-harbor", "LINEAR_API_KEY": "lin-harbor",
    "HARBOR_LINEAR_API_KEY": "lin-harbor-2", "ANTHROPIC_API_KEY": "sk-ant-harbor",
    "OPENAI_API_KEY": "sk-openai-harbor", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-harbor",
    "HARBOR_GITHUB_TOKEN_ENV": "SAMPLE_GH_PAT", "SAMPLE_GH_PAT": "ghp-named-by-pointer",
}


class PassThrough:
    """A stand-in for Harbor's install sandbox that runs the command as given (tests only)."""

    name = "pass-through test isolation"

    def prepare(self, command, worktree, env, git_dirs=()):
        return list(command), dict(env), lambda: None


PASS = PassThrough()
ALLOW = lambda: None  # a launch authorization that always passes


def dispatcher_supervisor(linear, db, worktree: Path, runner, ladder):
    """A Supervisor whose builder is reached through a real WorktreeDispatcher, as in production."""

    from harbor.supervisor import Supervisor, WorktreeDispatcher

    manager = SimpleNamespace(create=lambda ticket, **_: worktree, attach=lambda ticket: worktree)
    dispatcher = WorktreeDispatcher(manager, lambda path, wake: runner, db=db, project="SampleProject")
    supervisor = Supervisor(linear, db=db, dispatcher=dispatcher, unblock_ladder=ladder)
    supervisor._background_dispatch = True
    return supervisor


def fake_manager(tmp_path: Path, name: str = "pnpm", marker: str | None = ".modules.yaml") -> Path:
    """A stand-in package manager named ``name`` in ``tmp_path/bin``.

    Each run appends ``install`` to events.log and its arguments to args.log,
    dumps its environment, and writes node_modules (and ``marker`` in it). With
    ``tmp_path/fail-install`` present it prints that file's text (or the
    HAN-94 EPERM) to stderr and exits 1.
    """

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / name
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"tmp = pathlib.Path({str(tmp_path)!r})\n"
        "with (tmp / 'events.log').open('a') as handle:\n"
        "    handle.write('install\\n')\n"
        "with (tmp / 'args.log').open('a') as handle:\n"
        "    handle.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "(tmp / 'install-env.json').write_text(json.dumps(dict(os.environ)))\n"
        "fail = tmp / 'fail-install'\n"
        "if fail.exists():\n"
        f"    sys.stderr.write((fail.read_text() or {EPERM!r}) + '\\n')\n"
        "    raise SystemExit(1)\n"
        "modules = pathlib.Path.cwd() / 'node_modules'\n"
        "modules.mkdir(exist_ok=True)\n"
        f"marker = {marker!r}\n"
        "if marker:\n"
        "    (modules / marker).write_text('done\\n')\n"
    )
    script.chmod(0o755)
    return script


def _builder_script(tmp_path: Path) -> Path:
    """A fake provider CLI that logs its launch and the prompt it received."""

    path = tmp_path / "builder.py"
    path.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        f"with pathlib.Path({str(tmp_path / 'events.log')!r}).open('a') as handle:\n"
        "    handle.write('launch\\n')\n"
        f"pathlib.Path({str(tmp_path / 'prompt.txt')!r}).write_text(sys.stdin.read())\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'session-1'}), flush=True)\n"
        "print(json.dumps({'type': 'result', 'result': {'status': 'completed', 'outcome': 'pr_open', "
        "'waiting_on': 'none', 'commit_sha': 'c0ffee1', 'summary': 'done'}}), flush=True)\n"
    )
    path.chmod(0o755)
    return path


def _worktree(tmp_path: Path) -> Path:
    worktree = tmp_path / "wt" / "SAMPLE-1"
    worktree.mkdir(parents=True)
    (worktree / "package.json").write_text(json.dumps({"name": "sample", "dependencies": {"left-pad": "1.3.0"}}))
    (worktree / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\npackages: {left-pad@1.3.0: {}}\n")
    return worktree


def _ledger() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute(
        "CREATE TABLE runs (id TEXT PRIMARY KEY, ticket TEXT, role TEXT, worktree TEXT, pid INTEGER, pgid INTEGER, "
        "status TEXT, waiting_on TEXT, deadline_at TEXT, cost_usd REAL, final_json TEXT, started_at TEXT, finished_at TEXT)"
    )
    connection.commit()
    apply_phase4_migration(connection)
    return connection


class Setup:
    def __init__(self, tmp_path: Path, command: object = None, *, scripts: str = "on", isolation=PASS) -> None:
        self.tmp = tmp_path
        self.worktree = _worktree(tmp_path)
        self.command = (str(fake_manager(tmp_path)), "install") if command is None else command
        self.ledger = _ledger()
        self.manager = SimpleNamespace(install_command=self.command, root=tmp_path / "wt", install_timeout_seconds=60)
        self.scripts = scripts
        self.isolation = isolation

    def installed(self) -> None:
        """The state ``WorktreeManager.create`` leaves: installed, and recorded in Harbor's ledger."""

        modules = self.worktree / "node_modules"
        modules.mkdir(exist_ok=True)
        (modules / ".modules.yaml").write_text("layoutVersion: 5\n")
        record(self.ledger, self.worktree, self.command, status="installed")

    def runner(self, kind: type = CodexRunner, **extra: object) -> CodexRunner:
        options = dict(db=self.ledger, ticket="SAMPLE-1", run_id="run-1", deadline_seconds=30,
                       executable=str(_builder_script(self.tmp)))
        if kind is ClaudeRunner:
            options.update(model="claude-sonnet-5-5", reasoning_effort="medium")
        runner = kind(self.worktree, **{**options, **extra})
        runner.dependency_preparer = pre_turn_installer(self.manager, self.ledger, project="Sample",
                                                        isolation=self.isolation, scripts=self.scripts)
        return runner

    def events(self) -> list[str]:
        log = self.tmp / "events.log"
        return log.read_text().splitlines() if log.exists() else []

    def args(self) -> list[list[str]]:
        log = self.tmp / "args.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def prompt(self) -> str:
        return (self.tmp / "prompt.txt").read_text()

    def turn(self, runner: CodexRunner | None = None):
        runner = runner or self.runner()
        return asyncio.run(runner.start("Build SAMPLE-1", run_id="run-1", before_spawn=ALLOW))


def test_a_changed_lockfile_reinstalls_before_the_builder_launches(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    setup.installed()
    # A merge of main adds a dependency: only the lockfile and package.json change.
    (setup.worktree / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\npackages: {left-pad@1.3.0: {}, is-odd@3.0.1: {}}\n")
    result = setup.turn()
    assert result.status == "completed", result.error
    assert setup.events() == ["install", "launch"]
    assert "because pnpm-lock.yaml changed since Harbor's last install; it succeeded" in setup.prompt()
    # The new inputs are now the recorded ones: the next turn does not reinstall.
    setup.turn()
    assert setup.events() == ["install", "launch", "launch"]


@pytest.mark.parametrize("path", ["packages/app/package.json", "packages/app/pnpm-lock.yaml", ".npmrc",
                                  ".pnpmfile.cjs", ".yarnrc.yml", "patches/left-pad@1.3.0.patch"])
def test_nested_lockfiles_and_install_config_count_as_inputs(tmp_path: Path, path: str) -> None:
    setup = Setup(tmp_path)
    setup.installed()
    target = setup.worktree / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("changed by the builder\n")
    setup.turn()
    assert setup.events() == ["install", "launch"]
    assert f"{path} changed since Harbor's last install" in setup.prompt()


def test_install_output_is_never_an_input(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    setup.installed()
    nested = setup.worktree / "node_modules" / "left-pad"
    nested.mkdir(parents=True)
    (nested / "package.json").write_text("{}")
    setup.turn()
    assert setup.events() == ["launch"]


def test_an_unchanged_lockfile_does_not_reinstall(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    setup.installed()
    setup.turn()
    setup.turn()
    assert setup.events() == ["launch", "launch"]
    assert "found the dependencies up to date, so no install was needed" in setup.prompt()


@pytest.mark.parametrize("damage", ["deleted", "half-written"])
def test_missing_or_incomplete_node_modules_reinstalls(tmp_path: Path, damage: str) -> None:
    setup = Setup(tmp_path)
    setup.installed()
    if damage == "deleted":
        import shutil
        shutil.rmtree(setup.worktree / "node_modules")
        why = "node_modules is missing"
    else:
        # What the sandboxed pnpm left in HAN-94: node_modules/.pnpm but no finished install.
        (setup.worktree / "node_modules" / ".modules.yaml").unlink()
        (setup.worktree / "node_modules" / ".pnpm").mkdir()
        why = "node_modules is incomplete"
    result = setup.turn()
    assert result.status == "completed", result.error
    assert setup.events() == ["install", "launch"]
    assert why in setup.prompt()
    assert setup.args() == [["install", "--config.manage-package-manager-versions=false"]]
    assert "in pass-through test isolation with install scripts on" in setup.prompt()


def test_a_marker_the_package_manager_never_writes_does_not_reinstall_every_turn(tmp_path: Path) -> None:
    # npm, but the project ships no package-lock.json-producing install: no node_modules/.package-lock.json.
    setup = Setup(tmp_path, (str(fake_manager(tmp_path, "npm", marker=None)), "install"))
    (setup.worktree / "pnpm-lock.yaml").unlink()
    (setup.worktree / "package-lock.json").write_text("{}")
    setup.turn()
    setup.turn()
    setup.turn()
    assert setup.events() == ["install", "launch", "launch", "launch"]


def test_a_failed_install_blocks_with_the_literal_error_and_launches_nothing(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    setup.installed()
    setup.ledger.execute("INSERT INTO runs(id, ticket, role, worktree, status, waiting_on, session_id) "
                         "VALUES ('run-1', 'SAMPLE-1', 'builder', ?, 'waiting', 'review', 'session-1')",
                         (str(setup.worktree),))
    setup.ledger.commit()
    (setup.worktree / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\npackages: {is-odd@3.0.1: {}}\n")
    (tmp_path / "fail-install").write_text("")
    runner = setup.runner()
    result = asyncio.run(runner.resume("run-1", "Review feedback arrived", before_spawn=ALLOW))
    assert setup.events() == ["install"]  # the builder was never launched
    assert result.status == "blocked" and result.waiting_on == "human"
    assert result.blocker["kind"] == dependencies.BLOCKER_KIND == "dependency_install"
    assert EPERM in result.blocker["evidence"]
    assert EPERM in result.summary and "did not start this builder turn" in result.summary
    assert "answer this blocker" in result.blocker["recommendation"] and "SAMPLE-1" in result.blocker["recommendation"]
    row = setup.ledger.execute("SELECT status, terminal_reason, session_id, final_json FROM runs WHERE id='run-1'").fetchone()
    assert (row["status"], row["terminal_reason"], row["session_id"]) == ("blocked", "dependency_install_failed", "session-1")
    assert EPERM in json.loads(row["final_json"])["blocker"]["evidence"]
    # The failure is recorded, so the next turn tries again rather than trusting the new lockfile.
    assert dependencies.recorded(setup.ledger, setup.worktree).status == "failed"
    (tmp_path / "fail-install").unlink()
    result = asyncio.run(runner.resume("run-1", "Install fixed", before_spawn=ALLOW))
    assert setup.events() == ["install", "install", "launch"]
    assert "because the previous install did not succeed; it succeeded" in setup.prompt()


def test_a_refused_launch_never_installs(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    (setup.worktree / "pnpm-lock.yaml").write_text("changed\n")
    calls: list[str] = []

    def refuse() -> None:
        calls.append("authorize")
        raise RuntimeError("ticket is stopped")

    with pytest.raises(RuntimeError, match="ticket is stopped"):
        asyncio.run(setup.runner().start("Build SAMPLE-1", run_id="run-1", before_spawn=refuse))
    assert calls == ["authorize"] and setup.events() == []


def test_an_authorized_launch_is_authorized_again_after_the_install(tmp_path: Path) -> None:
    """B3: the install can take minutes, so the spawn re-checks the launch after it."""

    setup = Setup(tmp_path)
    (setup.worktree / "pnpm-lock.yaml").write_text("changed\n")
    order: list[str] = []

    def authorize() -> None:
        order.append("authorize:" + ",".join(setup.events()))

    asyncio.run(setup.runner().start("Build SAMPLE-1", run_id="run-1", before_spawn=authorize))
    assert order == ["authorize:", "authorize:install"]  # before the install, and again before the spawn
    assert setup.events() == ["install", "launch"]


def test_a_ticket_stopped_during_the_install_never_launches(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    (setup.worktree / "pnpm-lock.yaml").write_text("changed\n")

    def authorize() -> None:
        if "install" in setup.events():
            raise RuntimeError("ticket is stopped")

    with pytest.raises(RuntimeError, match="ticket is stopped"):
        asyncio.run(setup.runner().start("Build SAMPLE-1", run_id="run-1", before_spawn=authorize))
    assert setup.events() == ["install"]  # installed, then refused at spawn: no builder launch


def test_the_dispatcher_authorization_checks_without_side_effects_before_the_install(tmp_path: Path) -> None:
    """The pre-install check must not run the caller's launch step (replace_session) twice."""

    from harbor.supervisor import WorktreeDispatcher

    steps: list[str] = []
    dispatcher = WorktreeDispatcher(SimpleNamespace(), lambda *a: None, project="Sample")
    dispatcher._in_scope = lambda identifier: True
    dispatcher._run_is_current = lambda identifier, run_id: True
    authorization = dispatcher._launch_authorization("SAMPLE-1", "run-1", lambda: steps.append("replace_session"))
    authorization.check()
    assert steps == []
    authorization()
    assert steps == ["replace_session"]
    dispatcher._run_is_current = lambda identifier, run_id: False
    with pytest.raises(RuntimeError, match="no longer authorized"):
        authorization.check()


def test_a_launch_without_authorization_never_installs(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    (setup.worktree / "pnpm-lock.yaml").write_text("changed\n")
    asyncio.run(setup.runner().start("Build SAMPLE-1", run_id="run-1"))  # no before_spawn: fail closed
    assert setup.events() == ["launch"]


def test_a_dispatcher_launch_for_a_superseded_run_never_installs(tmp_path: Path) -> None:
    from harbor.supervisor import WorktreeDispatcher

    dispatcher = WorktreeDispatcher(SimpleNamespace(), lambda *a: None, project="Sample")
    dispatcher._run_is_current = lambda identifier, run_id: False  # another run took over the ticket
    with pytest.raises(RuntimeError, match="no longer authorized"):
        dispatcher._launch_authorization("SAMPLE-1", "run-1")()


def test_a_descendant_holding_the_output_open_cannot_outlast_the_deadline(tmp_path: Path) -> None:
    """N5: a daemon a postinstall starts in its own session keeps stdout open; Harbor still returns on time."""

    daemon = (
        "import subprocess, sys, time\n"
        # Escapes the install's process group, and inherits its stdout.
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], start_new_session=True)\n"
        "print('installed', flush=True)\n"
    )
    quick, script = tmp_path / "quick-install.py", tmp_path / "hung-install.py"
    quick.write_text(daemon)
    script.write_text(daemon + "time.sleep(120)\n")
    started = time.monotonic()
    code, output = dependencies.run_hardened([sys.executable, str(quick)], tmp_path, dict(os.environ), timeout=60)
    assert code == 0 and "installed" in output and time.monotonic() - started < 15
    started = time.monotonic()
    code, output = dependencies.run_hardened([sys.executable, str(script)], tmp_path, dict(os.environ), timeout=2)
    assert code == 124 and time.monotonic() - started < 20


def test_harbor_secrets_do_not_reach_the_pre_turn_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NPM_TOKEN", "the-project-registry-token")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    setup = Setup(tmp_path)
    setup.turn()
    env = json.loads((tmp_path / "install-env.json").read_text())
    leaked = {name for name, value in env.items() if value in SECRETS.values()}
    assert leaked == set()
    for name in ("GITHUB_TOKEN", "LINEAR_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "SAMPLE_GH_PAT"):
        assert name not in env
    assert "SSH_AUTH_SOCK" not in env and "GIT_DIR" not in env
    # pnpm may not switch to a package-manager version the worktree names.
    assert env["npm_config_manage_package_manager_versions"] == "false"
    # The install's own needs stay: PATH, HOME, and the project's registry token.
    assert env["PATH"] and env["HOME"] and env["NPM_TOKEN"] == "the-project-registry-token"


def test_the_github_token_named_by_the_transport_is_scrubbed() -> None:
    env = install_environment({"PATH": "/bin", "ACME_GH": "secret", "LANG": "kept", "NPM_TOKEN": "registry"},
                              extra_secrets=("ACME_GH", "NPM_TOKEN"))
    assert {name: env[name] for name in ("PATH", "LANG")} == {"PATH": "/bin", "LANG": "kept"}
    assert "ACME_GH" not in env and "NPM_TOKEN" not in env  # named by the transport: dropped even if allowlisted


def test_an_explicit_none_install_command_changes_nothing(tmp_path: Path) -> None:
    setup = Setup(tmp_path, command="none")
    assert pre_turn_installer(setup.manager, setup.ledger) is None
    runner = setup.runner()
    assert runner.dependency_preparer is None
    result = setup.turn(runner)
    assert result.status == "completed"
    assert setup.events() == ["launch"]
    assert setup.prompt() == "Build SAMPLE-1"
    tables = {row[0] for row in setup.ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "dependency_installs" not in tables


def test_an_unset_install_command_is_the_pnpm_default_not_none(tmp_path: Path) -> None:
    """``WorktreeManager`` turns an unset install_command into ``pnpm install``; only ``none`` turns this off."""

    from harbor.worktree import DEFAULT_INSTALL_COMMAND, _install_command

    manager = SimpleNamespace(install_command=_install_command(None), root=tmp_path, install_timeout_seconds=60)
    assert manager.install_command == DEFAULT_INSTALL_COMMAND == ("pnpm", "install")
    assert pre_turn_installer(manager, sqlite3.connect(":memory:")) is not None


def test_claude_builders_get_the_same_pre_turn_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def launched(self, context, instruction, *, resume, before_spawn=None):
        seen.append(instruction)
        return SimpleNamespace(status="waiting")

    monkeypatch.setattr(BaseRunner, "_execute", launched)
    setup = Setup(tmp_path)
    setup.installed()
    (setup.worktree / "package.json").write_text(json.dumps({"name": "sample", "dependencies": {"is-odd": "3.0.1"}}))
    runner = setup.runner(ClaudeRunner)
    asyncio.run(runner._execute(runner._new_context("run-1"), "Build SAMPLE-1", resume=False, before_spawn=ALLOW))
    assert setup.events() == ["install"] and len(seen) == 1
    assert "package.json changed since Harbor's last install" in seen[0]
    (tmp_path / "fail-install").write_text("")
    (setup.worktree / "pnpm-lock.yaml").write_text("changed\n")
    result = asyncio.run(runner._execute(runner._new_context("run-1"), "Build SAMPLE-1", resume=False,
                                         before_spawn=ALLOW))
    assert result.status == "blocked" and EPERM in result.blocker["evidence"]
    assert len(seen) == 1  # no Claude turn was launched


def test_the_builder_is_told_not_to_install_itself(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    setup.installed()
    setup.turn()
    prompt = setup.prompt()
    assert prompt.startswith("Build SAMPLE-1\n\nHarbor dependencies: before each turn Harbor")
    assert "Do not run install or reinstall commands yourself" in prompt
    assert "deletes or rewrites node_modules" in prompt
    assert "finish the turn: Harbor installs before the next one" in prompt


def test_worktree_creation_records_its_install_so_the_first_turn_does_not_repeat_it(tmp_path: Path) -> None:
    from harbor.worktree import WorktreeManager

    def git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    remote, checkout = tmp_path / "remote.git", tmp_path / "checkout"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(checkout)], check=True, capture_output=True)
    git(checkout, "checkout", "-b", "main")
    (checkout / "package.json").write_text(json.dumps({"name": "sample", "dependencies": {"left-pad": "1.3.0"}}))
    (checkout / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (checkout / ".gitignore").write_text("node_modules/\n")
    git(checkout, "add", "-A")
    git(checkout, "-c", "user.name=T", "-c", "user.email=t@example.test", "commit", "-m", "init")
    git(checkout, "push", "-u", "origin", "main")
    ledger = sqlite3.connect(":memory:")
    command = (str(fake_manager(tmp_path)), "install")

    def installer(path: Path, configured) -> None:
        subprocess.run(list(configured), cwd=path, check=True)

    manager = WorktreeManager(checkout, root=tmp_path / "wt", disk_usage=lambda _: 100.0,
                              install_command=list(command), custody=ledger, installer=installer,
                              pre_turn_install=True)
    worktree = manager.create("SAMPLE-1")
    assert (tmp_path / "events.log").read_text().splitlines() == ["install"]
    prepare = pre_turn_installer(manager, ledger, isolation=PASS)
    assert asyncio.run(prepare(worktree.path)).action == "current"
    assert (tmp_path / "events.log").read_text().splitlines() == ["install"]
    import shutil
    shutil.rmtree(worktree.path / "node_modules")
    check = asyncio.run(prepare(worktree.path))
    assert check.action == "installed" and check.scripts is True


def test_prepare_refuses_a_worktree_outside_harbors_root(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    check = asyncio.run(prepare_dependencies(outside, command=setup.command, connection=setup.ledger,
                                             root=tmp_path / "wt", isolation=PASS))
    assert check.failed and "refusing to install outside" in check.error
    assert setup.events() == []


def test_a_timed_out_install_kills_its_whole_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "slow-install.py"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    code, output = dependencies.run_hardened([sys.executable, str(script)], tmp_path, dict(os.environ), timeout=2)
    assert code == 124 and "timed out" in output and time.monotonic() - started < 30
    child = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the install's child process survived the timeout")


def test_a_failed_install_escalates_once_and_is_not_retried_every_poll(tmp_path: Path) -> None:
    """End to end through the supervisor and unblock ladder: one install attempt, no launch, one escalation."""

    from test_blocked_relaunch_loop import _db, _escalations, _human, _LinearWithComments, _poll_and_settle, _ticket
    from harbor.unblock import UnblockLadder

    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "package.json").write_text(json.dumps({"name": "sample", "dependencies": {"left-pad": "1.3.0"}}))
    (worktree / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (tmp_path / "fail-install").write_text("")
    comment = _human("human-1", "main moved; please merge it and continue", "2026-09-02T00:00:00+00:00")
    ticket = _ticket([comment])
    db = _db(worktree, ticket)
    linear = _LinearWithComments(ticket)

    async def first_mate(prompt: str, **kwargs: object) -> dict[str, str]:
        return {"disposition": "escalate", "reason": "A person must fix the dependency install."}

    runner = CodexRunner(worktree, db=db, ticket="SAMPLE-7", executable=str(_builder_script(tmp_path)), deadline_seconds=30)
    manager = SimpleNamespace(install_command=(str(fake_manager(tmp_path)), "install"), root=tmp_path,
                              install_timeout_seconds=60)
    runner.dependency_preparer = pre_turn_installer(manager, db, project="SampleProject", isolation=PASS)
    supervisor = dispatcher_supervisor(linear, db, worktree, runner,
                                       UnblockLadder(db, linear=linear, first_mate=first_mate, repo_path=worktree))
    events = tmp_path / "events.log"
    try:
        async def scenario() -> None:
            await _poll_and_settle(supervisor)
            assert events.read_text().splitlines() == ["install"], supervisor.last_error
            assert _escalations(db) == [("dependency_install", "open")], supervisor.last_error
            assert len(linear.posted) == 1 and "pre-turn dependency install" in linear.posted[0]
            for _ in range(5):
                await _poll_and_settle(supervisor)
            assert events.read_text().splitlines() == ["install"]
            assert _escalations(db) == [("dependency_install", "open")]
            assert len(linear.posted) == 1
            row = db.connection.execute("SELECT status, terminal_reason, final_json FROM runs WHERE id='run-7'").fetchone()
            assert (row[0], row[1]) == ("blocked", "dependency_install_failed")
            assert EPERM in json.loads(row[2])["blocker"]["evidence"]

            # The operator fixes the install and answers on the ticket: Harbor
            # installs first, then resumes the same session.
            (tmp_path / "fail-install").unlink()
            reply = _human("human-2", "Fixed the registry; continue.", "2026-09-09T00:00:00+00:00")
            linear.ticket = {**linear.ticket, "linear_comments": [*linear.ticket["linear_comments"], reply]}
            await _poll_and_settle(supervisor)
            assert events.read_text().splitlines() == ["install", "install", "launch"], supervisor.last_error

        asyncio.run(scenario())
    finally:
        db.close()


# --- opt-in: [builder] pre_turn_install (AGENTS.md: new capability is opt-in) ----------------------

OPT_IN = "[builder]\npre_turn_install = true\n"


def _with_builder(workflow_path: str, **builder: object) -> None:
    import tomllib
    from workflow_support import dumps

    path = Path(workflow_path)
    data = tomllib.loads(path.read_text())
    data.setdefault("builder", {}).update(builder)
    path.write_text(dumps(data))


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("command,opt_in,wired", [
    (("pnpm", "install"), None, False),   # absent: behaviour unchanged, nothing installs before a turn
    (("pnpm", "install"), False, False),
    (("pnpm", "install"), True, True),
    ("none", True, False),                # opted in, but there is no install to run
])
def test_the_pre_turn_install_is_wired_only_when_the_project_opts_in(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, command: object, opt_in: bool | None,
        wired: bool) -> None:
    from test_quota_fallback_switch_factory import project
    from harbor.cli import build_production_dispatcher
    from harbor.db import HarborDB

    other = "claude" if provider == "codex" else "codex"
    config = project(tmp_path, monkeypatch, provider, other)
    if opt_in is not None:
        _with_builder(config.workflow_path, pre_turn_install=opt_in)
    db = HarborDB(tmp_path / "harbor.db")
    try:
        manager = SimpleNamespace(install_command=command, root=tmp_path, install_timeout_seconds=60)
        _, _, factory = build_production_dispatcher(config, db, worktree_manager=manager)
        worktree = tmp_path / "SAMPLE-1"
        worktree.mkdir()
        runner = factory(worktree, SimpleNamespace(ticket={"identifier": "SAMPLE-1"}, run_id=None, action="build"))
        assert (runner.dependency_preparer is not None) is wired
        # The creation-time install follows the same switch: sandboxed and recorded only when opted in.
        assert manager.pre_turn_install is bool(opt_in)
    finally:
        db.close()


def test_opting_out_forgets_the_worktrees_install_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A record left from an opted-in period must not make rung 0 claim a reinstall that will never run."""

    from test_quota_fallback_switch_factory import project
    from harbor.cli import build_production_dispatcher
    from harbor.db import HarborDB

    config = project(tmp_path, monkeypatch, "codex", "claude")
    db = HarborDB(tmp_path / "harbor.db")
    try:
        worktree = tmp_path / "SAMPLE-1"
        worktree.mkdir()
        record(db.connection, worktree, ("pnpm", "install"), status="installed")
        manager = SimpleNamespace(install_command=("pnpm", "install"), root=tmp_path, install_timeout_seconds=60)
        _, _, factory = build_production_dispatcher(config, db, worktree_manager=manager)
        factory(worktree, SimpleNamespace(ticket={"identifier": "SAMPLE-1"}, run_id=None, action="build"))
        assert dependencies.recorded(db.connection, worktree) is None
    finally:
        db.close()


def _repository(tmp_path: Path) -> Path:
    def git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    remote, checkout = tmp_path / "remote.git", tmp_path / "checkout"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(checkout)], check=True, capture_output=True)
    git(checkout, "checkout", "-b", "main")
    (checkout / "package.json").write_text(json.dumps({"name": "sample", "dependencies": {"left-pad": "1.3.0"}}))
    (checkout / ".gitignore").write_text("node_modules/\n")
    git(checkout, "add", "-A")
    git(checkout, "-c", "user.name=T", "-c", "user.email=t@example.test", "commit", "-m", "init")
    git(checkout, "push", "-u", "origin", "main")
    return checkout


def test_without_the_opt_in_the_creation_install_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No opt-in: no install sandbox (so ~/.npmrc tokens and git+ssh still work) and no ledger record."""

    from harbor import install_sandbox
    from harbor.worktree import WorktreeManager

    def no_sandbox(*_args, **_kwargs):
        raise AssertionError("the install sandbox is opt-in ([builder] pre_turn_install)")

    monkeypatch.setattr(install_sandbox, "default_isolation", no_sandbox)
    monkeypatch.setattr(dependencies, "creation_install", no_sandbox)
    checkout = _repository(tmp_path)
    ledger = sqlite3.connect(":memory:")
    command = [str(fake_manager(tmp_path)), "install"]
    manager = WorktreeManager(checkout, root=tmp_path / "wt", disk_usage=lambda _: 100.0, install_command=command,
                              custody=ledger)
    assert manager.pre_turn_install is False
    worktree = manager.create("SAMPLE-1")
    assert (tmp_path / "events.log").read_text().splitlines() == ["install"]
    assert (worktree.path / "node_modules" / ".modules.yaml").is_file()
    assert dependencies.recorded(ledger, worktree.path) is None


def test_with_the_opt_in_the_creation_install_goes_through_harbors_installer(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from harbor import install_sandbox
    from harbor.worktree import WorktreeManager

    calls: list[object] = []
    monkeypatch.setattr(install_sandbox, "default_isolation", lambda repo=None: calls.append(repo) or PASS)
    checkout = _repository(tmp_path)
    ledger = sqlite3.connect(":memory:")
    command = [str(fake_manager(tmp_path)), "install"]
    manager = WorktreeManager(checkout, root=tmp_path / "wt", disk_usage=lambda _: 100.0, install_command=command,
                              custody=ledger, pre_turn_install=True)
    worktree = manager.create("SAMPLE-1")
    assert calls and (tmp_path / "events.log").read_text().splitlines() == ["install"]
    assert dependencies.recorded(ledger, worktree.path).status == "installed"


@pytest.mark.parametrize("text,expected", [("", False), ("[builder]\npre_turn_install = false\n", False),
                                           (OPT_IN, True)])
def test_the_opt_in_setting_defaults_off(text: str, expected: bool) -> None:
    import tomllib
    from harbor.config.workflow import builder_pre_turn_install

    assert builder_pre_turn_install(tomllib.loads(text)) is expected


@pytest.mark.parametrize("value", ['"true"', "1", '"on"'])
def test_the_opt_in_setting_fails_closed(value: str) -> None:
    import tomllib
    from harbor.config.workflow import builder_pre_turn_install

    with pytest.raises(ValueError, match="builder.pre_turn_install must be true or false"):
        builder_pre_turn_install(tomllib.loads(f"[builder]\npre_turn_install = {value}\n"))


def test_rung_zero_does_not_claim_a_reinstall_nobody_will_run(tmp_path: Path) -> None:
    """Without a pre-turn install record (opted out), scheduling a reinstall fixes nothing: escalate instead."""

    from harbor.facts.remediation import execute_remediation

    worktree = tmp_path / "wt" / "SAMPLE-1"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: /nowhere\n")
    ledger = sqlite3.connect(":memory:")
    blocker = {"kind": "runtime", "evidence": "Error: Cannot find module 'left-pad'"}
    result = asyncio.run(execute_remediation(blocker, cwd=worktree, ledger=ledger))
    assert result.attempted and not result.fixed
    record(ledger, worktree, ("pnpm", "install"), status="installed")
    result = asyncio.run(execute_remediation(blocker, cwd=worktree, ledger=ledger))
    assert result.fixed and dependencies.recorded(ledger, worktree).status == dependencies.STALE


@pytest.mark.parametrize("opt_in,command,available,expected,ok", [
    (False, ("pnpm", "install"), True, "pre-turn reinstall off ([builder] pre_turn_install absent)", True),
    (True, (), True, "pre_turn_install inactive (install_command is none)", True),
    (True, ("pnpm", "install"), True, "pre-turn reinstall on · install sandbox sandbox-exec", True),
    (True, ("pnpm", "install"), False, "this host has no install sandbox", False),
])
def test_doctor_reports_the_dependency_install_setting(monkeypatch: pytest.MonkeyPatch, opt_in: bool,
                                                       command: tuple[str, ...], available: bool,
                                                       expected: str, ok: bool) -> None:
    from harbor import install_sandbox

    monkeypatch.setattr(install_sandbox, "available", lambda: available)
    line, ready = dependencies.doctor_status(opt_in, command)
    assert line.startswith("Dependency installs: ") and expected in line, line
    assert ready is ok


def test_doctor_prints_the_dependency_install_line(tmp_path: Path) -> None:
    from test_github_transport import run_doctor

    out = run_doctor(tmp_path, "codex", None, workflow_extra="").stdout
    assert "Dependency installs: install_command none; nothing to install" in out, out


def test_a_ticket_stopped_during_a_failed_install_is_not_marked_blocked(tmp_path: Path) -> None:
    """N1 (round 6): the failed-install path re-checks the launch before recording a blocker or escalating."""

    setup = Setup(tmp_path)
    (setup.worktree / "pnpm-lock.yaml").write_text("changed\n")
    (tmp_path / "fail-install").write_text("")

    def authorize() -> None:
        if "install" in setup.events():
            raise RuntimeError("ticket is stopped")

    with pytest.raises(RuntimeError, match="ticket is stopped"):
        asyncio.run(setup.runner().start("Build SAMPLE-1", run_id="run-1", before_spawn=authorize))
    assert setup.events() == ["install"]


def test_the_post_install_hashing_runs_off_the_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """N7 (round 6): hashing a large worktree after the install must not stall the supervisor's loop."""

    import threading

    setup = Setup(tmp_path)
    (setup.worktree / "pnpm-lock.yaml").write_text("changed\n")
    threads: list[bool] = []
    original = dependencies.input_hashes

    def spy(*args, **kwargs):
        threads.append(threading.current_thread() is threading.main_thread())
        return original(*args, **kwargs)

    monkeypatch.setattr(dependencies, "input_hashes", spy)
    setup.turn()
    assert setup.events() == ["install", "launch"]
    assert threads and not any(threads), threads


def test_an_oversized_input_file_fails_closed_instead_of_being_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """N1 (round 7): a huge (or sparse 64 GiB) lockfile must not be read; inputs Harbor cannot observe refuse the install."""

    monkeypatch.setattr(dependencies, "INPUT_MAX_BYTES", 1024, raising=False)
    setup = Setup(tmp_path)
    with (setup.worktree / "pnpm-lock.yaml").open("wb") as handle:
        handle.truncate(1 << 30)  # sparse: 1 GiB that would be read in full
    check = asyncio.run(setup.runner().dependency_preparer(setup.worktree))
    assert check.failed and not check.ran, check.line()
    assert "pnpm-lock.yaml" in check.error and setup.events() == []


def test_a_fifo_input_fails_closed_without_blocking(tmp_path: Path) -> None:
    setup = Setup(tmp_path)
    (setup.worktree / "pnpm-lock.yaml").unlink()
    os.mkfifo(setup.worktree / "pnpm-lock.yaml")
    check = asyncio.run(asyncio.wait_for(setup.runner().dependency_preparer(setup.worktree), 10))
    assert check.failed and not check.ran and "pnpm-lock.yaml" in check.error

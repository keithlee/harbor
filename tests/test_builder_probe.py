"""``harbor doctor --probe`` and ``[builder] probe_on_start``: the real runner factory, with a shim model
that writes the edit file and runs the probe script, so every check runs for real in the builder's environment."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from harbor import probe as builder_probe
from workflow_support import materialize

PROJECT = "SampleProject"
SLUG = "sample-project-abc123def456"  # the lifecycle mock's Linear project

MODEL_SHIM = '''#!{python}
import json, os, pathlib, re, subprocess, sys
prompt = sys.stdin.read()
with open({log!r}, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "probe": "HARBOR-PROBE-EDIT" in prompt}}) + "\\n")
summary = "worked on the ticket"
found = re.search(r"HARBOR-PROBE-EDIT path=(\\S+) content=(\\S+)", prompt)
if found:
    try:
        pathlib.Path(found.group(1)).write_text(found.group(2))
    except OSError as exc:
        summary = f"Write refused: {{exc}}"
    done = subprocess.run(["sh", ".harbor-probe/probe.sh"], capture_output=True, text=True)
    summary = done.stdout + done.stderr + ("" if summary.startswith("worked") else summary)
    if os.environ.get("PROBE_SHIM_END") == "exit":
        sys.exit(1)
status = "not-a-status" if os.environ.get("PROBE_SHIM_END") == "invalid" else "completed"
print(json.dumps({{"type": "thread.started", "thread_id": "00000000-0000-4000-8000-000000000001"}}), flush=True)
print(json.dumps({{"type": "result", "result": {{"status": status, "outcome": "no_pr", "waiting_on": "none",
                  "pr_url": None, "summary": summary, "next_action": None, "blocker": None}}}}), flush=True)
'''

# Answers the GitHub helper's request (curl --config -) and logs its method; any other use succeeds.
FAKE_CURL = '''#!{python}
import sys
if "--config" in sys.argv:
    config = sys.stdin.read()
    method = [line for line in config.splitlines() if line.startswith("request = ")][0].split('"')[1]
    with open({log!r}, "a", encoding="utf-8") as handle:
        handle.write(method + "\\n")
    print("{{}}")
    print("200", end="")
'''


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=Harbor Test", "-c", "user.email=t@example.com", *args],
                          cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


class Project:
    """A throwaway registry, pipeline, repository and ledger, and the shim builder."""

    def __init__(self, tmp_path: Path, monkeypatch, *, provider: str = "codex", pipeline: str = "",
                 workflow: str = "", repository: str = "", install_command: str | None = "none") -> None:
        self.tmp = tmp_path
        remote, checkout = tmp_path / "origin.git", tmp_path / "checkout"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
        subprocess.run(["git", "clone", "-q", str(remote), str(checkout)], check=True, capture_output=True)
        git(checkout, "checkout", "-q", "-b", "main")
        (checkout / "README.md").write_text("sample\n", encoding="utf-8")
        git(checkout, "add", "README.md")
        git(checkout, "commit", "-q", "-m", "initial")
        git(checkout, "push", "-q", "-u", "origin", "main")
        self.repo, self.remote = checkout, remote
        model = "claude-sonnet-5-5" if provider == "claude" else "test-model"
        materialize(checkout, extra=workflow, models={"controller": {"model": model, "reasoning_effort": "medium"}})
        self.root = tmp_path / "wt"
        pipeline_path = tmp_path / "pipeline.md"
        pipeline_path.write_text(
            f"# Pipeline\nlinear_project_slug: {SLUG}\nlinear_team: SAMPLE\nhold_all: false\n"
            f"builder_provider: {provider}\nlinear_api_url: https://linear.invalid/graphql\n"
            f"worktree_root: {self.root}\n" + ("" if "install_command" in pipeline or install_command is None
                                                  else f"install_command: {install_command}\n")
            + pipeline, encoding="utf-8")
        registry = tmp_path / "projects.md"
        registry.write_text(
            "| name | repo_path | pipeline_path | linear_project_slug | linear_team | github_repository |\n"
            "| --- | --- | --- | --- | --- | --- |\n"
            f"| {PROJECT} | {checkout} | {pipeline_path} | {SLUG} | SAMPLE | {repository} |\n", encoding="utf-8")
        self.log = tmp_path / "launches.jsonl"
        shim = tmp_path / "bin" / "model"
        shim.parent.mkdir()
        shim.write_text(MODEL_SHIM.format(python=sys.executable, log=str(self.log)), encoding="utf-8")
        shim.chmod(0o755)
        self.db_path = tmp_path / "state" / "harbor.db"
        monkeypatch.setenv("HARBOR_PROJECTS_FILE", str(registry))
        monkeypatch.setenv("HARBOR_DB_PATH", str(self.db_path))
        monkeypatch.setenv("HARBOR_CODEX_EXECUTABLE", str(shim))
        monkeypatch.setenv("HARBOR_CLAUDE_EXECUTABLE", str(shim))
        if repository:
            monkeypatch.setenv("GITHUB_TOKEN", "dummy-token-value")

    @property
    def config(self):
        from harbor.config.projects import get_project
        return get_project(PROJECT)

    def probe(self, **kwargs) -> builder_probe.ProbeReport:
        return asyncio.run(builder_probe.run_probe(self.config, **kwargs))

    def launches(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def leftovers(self) -> tuple[list[str], str, str]:
        """Probe worktree directories, git worktrees and probe branches still present."""

        dirs = [p.name for p in self.root.iterdir()] if self.root.exists() else []
        return dirs, git(self.repo, "worktree", "list"), git(self.repo, "branch", "--list", "harbor/HARBOR-PROBE-*")


def check(report: builder_probe.ProbeReport, name: str) -> builder_probe.Check:
    return next(item for item in report.checks if item.name == name)


def failed(report: builder_probe.ProbeReport) -> list[str]:
    return [item.name for item in report.checks if not item.ok]


def assert_clean(project: Project) -> None:
    dirs, worktrees, branches = project.leftovers()
    dirs = [name for name in dirs if name.startswith("HARBOR-PROBE")]
    assert dirs == [] and "HARBOR-PROBE" not in worktrees and branches == "", (dirs, worktrees, branches)


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_a_ready_builder_passes_every_check_and_leaves_nothing_behind(tmp_path, monkeypatch, provider) -> None:
    project = Project(tmp_path, monkeypatch, provider=provider)
    report = project.probe()
    assert report.passed, report.lines()
    assert [item.name for item in report.checks] == ["launch", "harbor", "github", "edit"]
    assert len(project.launches()) == 1 and project.launches()[0]["probe"]
    assert_clean(project)
    # The probe's run row went to a throwaway ledger, not the project's.
    if project.db_path.exists():
        import sqlite3
        with contextlib.closing(sqlite3.connect(project.db_path)) as ledger:
            tables = {row[0] for row in ledger.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "runs" in tables:
                assert ledger.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_the_probe_launches_the_same_argv_as_a_real_dispatch(tmp_path, monkeypatch, provider) -> None:
    from harbor.cli import build_production_dispatcher
    from harbor.db import HarborDB
    from harbor.wake import Wake

    workflow = '[builder]\nsandbox = true\npermission_mode = "dontAsk"\n' if provider == "claude" else ""
    project = Project(tmp_path, monkeypatch, provider=provider, workflow=workflow)
    assert project.probe().passed
    probe_launch = project.launches()[0]
    probe_path = probe_launch["cwd"]
    probe_name = Path(probe_path).name

    db = HarborDB(tmp_path / "dispatch.db")
    try:
        _, manager, factory = build_production_dispatcher(project.config, db)
        worktree = manager.create("SAMPLE-1")
        runner = factory(worktree, Wake(ticket={"identifier": "SAMPLE-1"}, action="build"))
        dispatch = runner.command("x", run_id="harbor-run-1")
    finally:
        db.close()

    def normal(argv: list[str], path: str, name: str) -> list[str]:
        return [item.replace(str(Path(path).resolve()), "<WT>").replace(name, "<T>") for item in argv]

    assert normal(probe_launch["argv"], probe_path, probe_name) == normal(
        dispatch[1:], str(worktree.path), "SAMPLE-1")


def test_harbor_not_on_the_builder_path_fails_the_harbor_check(tmp_path, monkeypatch) -> None:
    from harbor.builder_env import BuilderEnvironment
    project = Project(tmp_path, monkeypatch)
    # What a shell startup file that replaces PATH does to the builder.
    monkeypatch.setattr(BuilderEnvironment, "path", property(lambda self: "/usr/bin:/bin"))
    report = project.probe()
    assert failed(report) == ["harbor"], report.lines()
    assert "not on the builder PATH" in check(report, "harbor").detail
    assert "PATH" in check(report, "harbor").fix and "HARBOR_PROJECTS_FILE" in check(report, "harbor").fix
    assert_clean(project)


def test_a_read_only_worktree_fails_the_edit_check(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch)

    def read_only(runner) -> None:
        (runner.worktree / ".harbor-probe").chmod(0o555)

    report = project.probe(before_launch=read_only)
    assert failed(report) == ["edit"], report.lines()
    assert "worktree_root" in check(report, "edit").fix and "Full Disk Access" in check(report, "edit").fix
    assert_clean(project)


def test_an_unreachable_allowed_domain_fails_its_check(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, workflow='[builder]\nallowed_domains = ["unreachable.invalid"]\n')
    report = project.probe()
    assert failed(report) == ["domain:unreachable.invalid"], report.lines()
    assert "[builder] allowed_domains" in check(report, "domain:unreachable.invalid").fix
    assert_clean(project)


def test_a_helper_that_cannot_read_github_fails_the_github_check(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, repository="example/sample",
                      pipeline="github_api_url: https://github-api.invalid/api/graphql\n")
    report = project.probe()
    assert failed(report) == ["github"], report.lines()
    assert "curl failed" in check(report, "github").detail
    assert "github_token_env" in check(report, "github").fix and "github_api_url" in check(report, "github").fix
    assert "dummy-token-value" not in "\n".join(report.lines())
    assert_clean(project)


def test_a_helper_that_reads_github_passes_with_get_only(tmp_path, monkeypatch) -> None:
    curl_log = tmp_path / "curl.log"
    fake = tmp_path / "fakebin" / "curl"
    fake.parent.mkdir()
    fake.write_text(FAKE_CURL.format(python=sys.executable, log=str(curl_log)), encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    project = Project(tmp_path, monkeypatch, repository="example/sample")
    report = project.probe()
    assert report.passed, report.lines()
    assert check(report, "github").detail == "read example/sample"
    assert curl_log.read_text().split() == ["GET"]


def test_a_missing_install_command_fails_the_install_check(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, pipeline="install_command: no-such-installer-xyz install\n")
    report = project.probe()
    # Once where Harbor runs it (worktree creation), once in the builder's own environment.
    assert failed(report) == ["install", "install"], report.lines()
    assert [item.detail for item in report.checks if item.name == "install"] == [
        "no-such-installer-xyz not found on Harbor's PATH", "no-such-installer-xyz not found on PATH"]
    assert all("install_command" in item.fix for item in report.checks if item.name == "install")
    assert_clean(project)


def test_a_missing_test_command_fails_its_check(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, workflow='[checks.tests]\ncommand = ["no-such-test-runner-xyz"]\n')
    report = project.probe()
    assert failed(report) == ["check:tests"], report.lines()
    assert "[checks.tests] command" in check(report, "check:tests").fix
    assert_clean(project)


def test_a_device_the_builder_cannot_reach_fails_its_check(tmp_path, monkeypatch) -> None:
    # An adb that lists no device, first on PATH; Harbor's own device boot is skipped.
    fake = tmp_path / "fakebin" / "adb"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nprintf 'List of devices attached\\n\\n'\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr("harbor.device_boot.prepare_devices", lambda platforms: [])
    project = Project(tmp_path, monkeypatch, provider="claude", workflow='[builder]\ndevice_proof = ["android", "web"]\n')
    report = project.probe()
    assert failed(report) == ["device:android"], report.lines()
    assert check(report, "device:web").ok
    assert "[builder] device_proof android" in check(report, "device:android").fix
    assert_clean(project)


def test_a_builder_that_cannot_launch_fails_the_launch_check(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, provider="claude")
    monkeypatch.setenv("HARBOR_CLAUDE_EXECUTABLE", str(tmp_path / "missing-claude"))
    report = project.probe()
    assert failed(report) == ["launch"], report.lines()
    assert "HARBOR_CLAUDE_EXECUTABLE" in check(report, "launch").fix
    assert_clean(project)


def test_a_crash_mid_probe_still_removes_the_worktree(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch)
    seen: list[Path] = []

    def crash(runner) -> None:
        seen.append(runner.worktree)
        (runner.worktree / "stray.txt").write_text("left by a crashed probe")
        raise RuntimeError("probe crashed")

    with pytest.raises(RuntimeError, match="probe crashed"):
        project.probe(before_launch=crash)
    assert seen and not seen[0].exists()
    assert_clean(project)


def test_the_cleanup_refuses_anything_but_a_probe_worktree(tmp_path) -> None:
    (tmp_path / "SAMPLE-1").mkdir()
    with pytest.raises(ValueError, match="not a probe worktree"):
        builder_probe.discard_worktree(tmp_path, tmp_path, tmp_path / "SAMPLE-1", "harbor/SAMPLE-1")
    assert (tmp_path / "SAMPLE-1").is_dir()


def _doctor(project: Project, *, probe: bool) -> tuple[int, str]:
    from harbor.cli import _doctor as doctor
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = asyncio.run(doctor(PROJECT, probe=probe))
    return code, out.getvalue()


class RecordingLinear:
    """A Linear client that records every call; only reads are expected."""

    calls: list[str] = []

    def __init__(self, **kwargs) -> None:
        pass

    async def health(self) -> bool:
        self.calls.append("health")
        return True

    async def list_projects(self) -> list[dict]:
        self.calls.append("list_projects")
        return [{"slugId": SLUG, "name": PROJECT, "id": "project-1"}]

    async def close(self) -> None:
        pass

    def __getattr__(self, name: str):
        async def record(*args, **kwargs):
            self.calls.append(name)
        return record


def test_doctor_probe_makes_no_linear_or_github_write(tmp_path, monkeypatch) -> None:
    curl_log = tmp_path / "curl.log"
    fake = tmp_path / "fakebin" / "curl"
    fake.parent.mkdir()
    fake.write_text(FAKE_CURL.format(python=sys.executable, log=str(curl_log)), encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    project = Project(tmp_path, monkeypatch, repository="example/sample")
    RecordingLinear.calls = []
    github_calls: list[str] = []

    class RecordingGitHub:
        def __init__(self, *args, **kwargs) -> None:
            github_calls.append("construct")

        @classmethod
        def from_profile(cls, *args, **kwargs):
            return cls()

        def __getattr__(self, name: str):
            github_calls.append(name)
            raise AssertionError(f"doctor --probe called GitHubClient.{name}")

    monkeypatch.setattr("harbor.cli.LinearClient", RecordingLinear)
    monkeypatch.setattr("harbor.clients.linear.LinearClient", RecordingLinear)
    monkeypatch.setattr("harbor.cli.GitHubClient", RecordingGitHub)
    monkeypatch.setattr("harbor.clients.github.GitHubClient", RecordingGitHub)
    code, out = _doctor(project, probe=True)
    assert "Probe: passed (codex builder)" in out, out
    assert code == 0, out
    assert set(RecordingLinear.calls) <= {"health", "list_projects"}, RecordingLinear.calls
    assert github_calls == []
    assert set(curl_log.read_text().split()) == {"GET"}
    assert_clean(project)


def test_doctor_reports_a_failed_probe_and_a_crash_without_a_traceback(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, workflow='[builder]\nallowed_domains = ["unreachable.invalid"]\n')
    monkeypatch.setattr("harbor.cli.LinearClient", RecordingLinear)
    code, out = _doctor(project, probe=True)
    assert code == 1 and "Probe domain:unreachable.invalid: FAILED" in out and "Probe: FAILED" in out, out

    async def crash(config, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(builder_probe, "run_probe", crash)
    code, out = _doctor(project, probe=True)
    assert code == 1 and "Probe: FAILED (the probe crashed: RuntimeError: boom)" in out, out


def test_plain_doctor_reports_the_startup_probe_setting_and_launches_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("harbor.cli.LinearClient", RecordingLinear)
    project = Project(tmp_path, monkeypatch)
    _, out = _doctor(project, probe=False)
    assert "Startup probe: off (set [builder] probe_on_start = true" in out, out
    assert "Probe " not in out and project.launches() == []
    on = Project(tmp_path / "on", monkeypatch, workflow="[builder]\nprobe_on_start = true\n")
    _, out = _doctor(on, probe=False)
    assert "Startup probe: on ([builder] probe_on_start = true)" in out, out
    assert on.launches() == []


def test_probe_on_start_must_be_a_boolean(tmp_path) -> None:
    from harbor.config.workflow import load_workflow
    with pytest.raises(ValueError, match="builder.probe_on_start must be true or false"):
        load_workflow(materialize(tmp_path, extra='[builder]\nprobe_on_start = "yes"\n'))


# --- harbor start --------------------------------------------------------------------------

def _start(project: Project, monkeypatch) -> tuple[int, list[str], str]:
    """``harbor start`` for one poll against the lifecycle mock's Linear board holding one Todo ticket.

    Returns (exit code, supervisors built, output). The poll's builder turns
    are awaited, so a dispatched ticket shows up as a non-probe launch.
    """

    from harbor import cli
    from lifecycle_mock import World

    async def one_poll(supervisor, console, *, once, shadow):
        await supervisor.start()
        for _ in range(50):
            tasks = [task for task in supervisor._dispatch_tasks.values() if not task.done()]
            if not tasks:
                break
            await asyncio.gather(*tasks, return_exceptions=True)
        return 0

    monkeypatch.setattr(cli, "_run_console", one_poll)

    world = World(project.remote)
    world.create_ticket("Add a banner", "Show a banner.")
    built: list[str] = []
    real = cli.Supervisor

    def supervisor(*args, **kwargs):
        built.append("supervisor")
        return real(*args, **kwargs)

    monkeypatch.setattr(cli, "Supervisor", supervisor)
    err, out = io.StringIO(), io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        code = asyncio.run(cli._start(PROJECT, once=True, linear_client=world.linear_client()()))
    return code, built, err.getvalue() + out.getvalue()


def test_start_with_a_failing_probe_dispatches_nothing(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, workflow=(
        '[builder]\nprobe_on_start = true\nallowed_domains = ["unreachable.invalid"]\n'))
    code, built, output = _start(project, monkeypatch)
    assert code == 2, output
    assert "the builder probe failed, so no ticket is dispatched" in output
    assert built == []
    assert [launch for launch in project.launches() if not launch["probe"]] == []
    assert len(project.launches()) == 1  # the probe itself
    assert_clean(project)


def test_start_with_a_passing_probe_goes_on_to_supervise(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, workflow="[builder]\nprobe_on_start = true\n")
    code, built, output = _start(project, monkeypatch)
    assert built == ["supervisor"], output
    assert "Probe: passed (codex builder)" in output
    assert [launch["probe"] for launch in project.launches()] == [True, False]  # the probe, then SAMPLE-1
    assert_clean(project)
    # A second start with nothing changed uses the cached pass.
    before = len([launch for launch in project.launches() if launch["probe"]])
    code, built, output = _start(project, monkeypatch)
    assert "(cached)" in output and built == ["supervisor"], output
    assert len([launch for launch in project.launches() if launch["probe"]]) == before


def test_start_without_the_setting_never_probes(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch)
    code, built, output = _start(project, monkeypatch)
    assert built == ["supervisor"], output
    # The ticket is dispatched as before, and no probe ran.
    assert [launch["probe"] for launch in project.launches()] == [False]
    assert Path(project.launches()[0]["cwd"]).name == "SAMPLE-1"
    assert "builder probe" not in output
    assert not builder_probe.cache_path(project.db_path).exists()


# --- the cache -------------------------------------------------------------------------------

def _gate(config, workflow, db_path: Path) -> str:
    out: list[str] = []
    asyncio.run(builder_probe.startup_gate(config, workflow, db_path, out=out.append))
    return "\n".join(out)


@pytest.fixture
def counted(monkeypatch):
    runs: list[str] = []
    outcome = {"passed": True}

    async def run(config, **kwargs):
        runs.append(config.name)
        report = builder_probe.ProbeReport("codex")
        report.checks.append(builder_probe.Check("launch", outcome["passed"], "stub", "fix"))
        return report

    monkeypatch.setattr(builder_probe, "run_probe", run)
    return runs, outcome


def _cache_config(tmp_path: Path, extra: str = ""):
    from harbor.config.projects import ProjectConfig
    from harbor.config.workflow import load_workflow
    path = materialize(tmp_path / "repo", extra="[builder]\nprobe_on_start = true\n" + extra)
    config = ProjectConfig(name=PROJECT, linear_project_slug="sample", repo_path=tmp_path / "repo",
                           workflow_path=str(path), install_command="none")
    return config, load_workflow(path)


def test_the_cache_hits_on_an_unchanged_digest_and_version(tmp_path, counted) -> None:
    runs, _ = counted
    config, workflow = _cache_config(tmp_path)
    _gate(config, workflow, tmp_path / "harbor.db")
    assert "(cached)" in _gate(config, workflow, tmp_path / "harbor.db")
    assert runs == [PROJECT]


def test_the_cache_misses_when_the_config_changes(tmp_path, counted) -> None:
    import dataclasses
    from harbor.config.workflow import load_workflow
    runs, _ = counted
    config, workflow = _cache_config(tmp_path)
    _gate(config, workflow, tmp_path / "harbor.db")
    _gate(dataclasses.replace(config, install_command="pnpm install"), workflow, tmp_path / "harbor.db")
    assert len(runs) == 2
    edited = Path(config.workflow_path)
    edited.write_text(edited.read_text().replace('mode = "after_merge"', 'mode = "manual"'))
    _gate(config, load_workflow(edited), tmp_path / "harbor.db")
    assert len(runs) == 3


def test_the_cache_misses_when_the_harbor_version_changes(tmp_path, counted, monkeypatch) -> None:
    import harbor
    runs, _ = counted
    config, workflow = _cache_config(tmp_path)
    _gate(config, workflow, tmp_path / "harbor.db")
    monkeypatch.setattr(harbor, "__version__", harbor.__version__ + ".post1")
    assert "(cached)" not in _gate(config, workflow, tmp_path / "harbor.db")
    assert len(runs) == 2


def test_a_failing_probe_refuses_start_and_is_never_cached(tmp_path, counted) -> None:
    runs, outcome = counted
    outcome["passed"] = False
    config, workflow = _cache_config(tmp_path)
    for _ in range(2):
        with pytest.raises(ValueError, match="the builder probe failed"):
            _gate(config, workflow, tmp_path / "harbor.db")
    assert len(runs) == 2
    outcome["passed"] = True
    _gate(config, workflow, tmp_path / "harbor.db")
    assert len(runs) == 3


def test_the_gate_is_a_no_op_when_the_setting_is_off(tmp_path, counted) -> None:
    runs, _ = counted
    from harbor.config.projects import ProjectConfig
    from harbor.config.workflow import load_workflow
    path = materialize(tmp_path / "repo")
    config = ProjectConfig(name=PROJECT, linear_project_slug="sample", repo_path=tmp_path / "repo",
                           workflow_path=str(path), install_command="none")
    assert _gate(config, load_workflow(path), tmp_path / "harbor.db") == ""
    assert runs == [] and not builder_probe.cache_path(tmp_path / "harbor.db").exists()


def test_fix_messages_name_a_config_key_or_permission_for_every_check() -> None:
    for name, needle in [("launch", "builder_provider"), ("script", "permission_mode"), ("harbor", "PATH"),
                         ("github", "github_token_env"), ("edit", "worktree_root"), ("install", "install_command"),
                         ("check:lint", "[checks.lint]"), ("domain:example.test", "[builder] allowed_domains"),
                         ("device:android", "device_proof"), ("device:ios", "device_proof"),
                         ("device:web", "allowLocalBinding")]:
        assert needle in builder_probe.fix_for(name, "codex"), name


def test_results_are_read_from_the_summary_when_the_file_is_missing(tmp_path) -> None:
    result = SimpleNamespace(status="completed", summary="HARBOR-PROBE\tharbor\tok\t/bin/harbor\n"
                                                         "HARBOR-PROBE\tgithub\tok\tskipped\n"
                                                         "HARBOR-PROBE\tedit\tfail\tBash cannot write")
    checks = builder_probe._checks(tmp_path, result, "codex", "", {}, (), ())
    assert [(c.name, c.ok) for c in checks] == [("launch", True), ("harbor", True), ("github", True), ("edit", False)]
    none = builder_probe._checks(tmp_path, SimpleNamespace(status="completed", summary="refused"), "claude", "", {}, (), ())
    assert [(c.name, c.ok) for c in none] == [("launch", True), ("script", False)]


# --- review fixes: install/test commands start, set-up and worktree failures, digest coverage ------------

def test_start_command_stops_a_running_command_and_everything_it_spawned(tmp_path) -> None:
    import time
    pidfile = tmp_path / "child.pid"
    began = time.monotonic()
    ok, detail = builder_probe.start_command(
        ["sh", "-c", f"sleep 60 & echo $! > {pidfile}; sleep 60"], window=1.0)
    assert ok and "running after 1s; stopped" in detail, detail
    assert time.monotonic() - began < 8
    child = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)


def test_start_command_reports_launch_failures(tmp_path) -> None:
    script = tmp_path / "not-executable.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    assert builder_probe.start_command([str(script)], window=1.0) == (False, f"{script} is not executable")
    assert builder_probe.start_command(["no-such-command-xyz"], window=1.0) == (False, "no-such-command-xyz not found on PATH")
    ok, detail = builder_probe.start_command(["sh", "-c", "exit 127"], window=1.0)
    assert not ok and "exited 127 at launch" in detail
    # A command that launched and failed on its own (a failing test run) still started.
    assert builder_probe.start_command(["false"], window=1.0) == (True, "false started (exited 1 within 1s)")


def test_the_probe_starts_each_test_command_in_the_builder_and_stops_it(tmp_path, monkeypatch) -> None:
    pidfile = tmp_path / "check-child.pid"
    project = Project(tmp_path, monkeypatch, workflow=(
        f'[checks.tests]\ncommand = ["sh", "-c", "sleep 60 & echo $! > {pidfile}; sleep 60"]\n'))
    report = project.probe()
    assert report.passed, report.lines()
    assert "sh started (running after 3s; stopped)" == check(report, "check:tests").detail
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
    assert_clean(project)


def test_a_test_command_that_cannot_launch_fails_its_check(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, workflow='[checks.tests]\ncommand = ["sh", "-c", "exit 126"]\n')
    report = project.probe()
    assert failed(report) == ["check:tests"], report.lines()
    assert "exited 126 at launch" in check(report, "check:tests").detail
    assert_clean(project)


def test_a_missing_github_token_names_github_token_env(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, repository="example/sample")
    monkeypatch.delenv("GITHUB_TOKEN")
    report = project.probe()
    assert failed(report) == ["github"], report.lines()
    assert "no GitHub token" in check(report, "github").detail
    assert check(report, "github").fix.startswith("github_token_env: export the variable")
    assert_clean(project)


def test_an_mcp_transport_on_codex_names_the_transport_setting(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, workflow='[github]\ntransport = "mcp"\n')
    report = project.probe()
    assert failed(report) == ["github"], report.lines()
    assert check(report, "github").fix.startswith('[github] transport = "rest"')


def test_a_missing_install_command_setting_names_install_command(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, install_command=None)
    report = project.probe()
    assert failed(report) == ["install"], report.lines()
    assert "install_command" in check(report, "install").fix and "explicitly" in check(report, "install").fix


def test_an_unreachable_remote_is_a_worktree_failure_naming_git_remote(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch)
    git(project.repo, "remote", "set-url", "origin", str(tmp_path / "missing-remote.git"))
    report = project.probe()
    assert failed(report) == ["worktree"], report.lines()
    assert "git fetch" in check(report, "worktree").detail
    assert "git_remote" in check(report, "worktree").fix and "base_branch" in check(report, "worktree").fix
    assert_clean(project)


def test_a_disk_below_the_floor_is_a_worktree_failure_naming_disk_floor_gb(tmp_path, monkeypatch) -> None:
    project = Project(tmp_path, monkeypatch, pipeline="disk_floor_gb: 1000000\n")
    report = project.probe()
    assert failed(report) == ["worktree"], report.lines()
    assert check(report, "worktree").fix.startswith("disk_floor_gb")
    assert_clean(project)


@pytest.mark.parametrize("line", ["github_api_url: https://ghe.example.test/api/graphql",
                                  "github_token_env: SAMPLE_GITHUB_TOKEN"])
def test_the_cache_misses_when_a_pipeline_file_github_setting_changes(tmp_path, monkeypatch, counted, line) -> None:
    from harbor.config.workflow import load_workflow
    runs, _ = counted
    project = Project(tmp_path, monkeypatch, repository="example/sample",
                      workflow="[builder]\nprobe_on_start = true\n")
    workflow = load_workflow(Path(project.config.workflow_path))
    _gate(project.config, workflow, project.db_path)
    assert "(cached)" in _gate(project.config, workflow, project.db_path)
    pipeline = tmp_path / "pipeline.md"
    pipeline.write_text(pipeline.read_text() + line + "\n")
    assert "(cached)" not in _gate(project.config, workflow, project.db_path)
    assert len(runs) == 2


def test_a_hanging_device_command_fails_its_own_check_promptly(tmp_path, monkeypatch) -> None:
    import time
    pidfile = tmp_path / "adb.pid"
    fake = tmp_path / "fakebin" / "adb"
    fake.parent.mkdir()
    fake.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 600\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr("harbor.device_boot.prepare_devices", lambda platforms: [])
    monkeypatch.setattr(builder_probe, "CHECK_TIMEOUT_SECONDS", 2.0, raising=False)
    monkeypatch.setattr(builder_probe, "PROBE_DEADLINE_SECONDS", 40.0)  # bounds the run without the fix
    project = Project(tmp_path, monkeypatch, provider="claude", workflow='[builder]\ndevice_proof = ["android"]\n')
    began = time.monotonic()
    report = project.probe()
    assert time.monotonic() - began < 30, report.lines()
    assert failed(report) == ["device:android"], report.lines()
    assert "adb timed out after 2s" in check(report, "device:android").detail
    assert check(report, "device:android").fix.startswith("[builder] device_proof android")
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
    assert_clean(project)


def test_a_turn_that_ends_early_names_the_first_unreported_check(tmp_path) -> None:
    (tmp_path / ".harbor-probe").mkdir()
    (tmp_path / ".harbor-probe" / "result.tsv.tmp").write_text(
        "HARBOR-PROBE\tharbor\tok\t/bin/harbor\nHARBOR-PROBE\tgithub\tok\tskipped\n")
    result = SimpleNamespace(status="failed", error="deadline exceeded", summary="")
    checks = builder_probe._checks(tmp_path, result, "claude", (), {}, (), ("android",))
    assert [(c.name, c.ok) for c in checks] == [
        ("launch", False), ("harbor", True), ("github", True), ("edit", False), ("device:android", False)]
    assert "deadline exceeded" in checks[3].detail and checks[3].fix == builder_probe.fix_for("edit", "claude")
    assert checks[4].detail == "not reached" and checks[4].fix.startswith("[builder] device_proof android")


@pytest.mark.parametrize("end", ["exit", "invalid"])
def test_a_turn_without_a_schema_valid_result_fails_launch_even_when_every_check_passed(tmp_path, monkeypatch, end) -> None:
    project = Project(tmp_path, monkeypatch, workflow="[builder]\nprobe_on_start = true\n")
    monkeypatch.setenv("PROBE_SHIM_END", end)
    report = project.probe()
    assert failed(report) == ["launch"] and not report.passed, report.lines()
    assert "did not return a schema-valid result" in check(report, "launch").detail
    assert check(report, "launch").fix == builder_probe.fix_for("launch", "codex")
    from harbor.config.workflow import load_workflow
    with pytest.raises(ValueError, match="the builder probe failed"):
        _gate(project.config, load_workflow(Path(project.config.workflow_path)), project.db_path)
    assert not builder_probe.cached_pass(project.db_path, PROJECT, builder_probe.config_digest(
        project.config, load_workflow(Path(project.config.workflow_path))))
    assert_clean(project)

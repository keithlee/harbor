"""A project's ``github_token_env`` is the only GitHub token its builders see.

Regression: #50 made ``github_token_env`` the project's single GitHub token
(Harbor's readers never fall back to a broader ``GITHUB_TOKEN``/``GH_TOKEN``),
but ``harbor start`` still pinned ``GITHUB_TOKEN`` and ``GH_TOKEN`` into every
builder's environment, and runners inherit Harbor's own ``os.environ``. So a
broad token the operator happened to export reached every builder process and
its child agents, and ``harbor doctor`` named it as the builder's "GitHub token
variable" when the project's own variable was unset.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from harbor import cli
from harbor.config.projects import ProjectConfig
from harbor.db import HarborDB
from harbor.wake import Wake
from workflow_support import config

NARROW = "narrow-project-token-value"
BROAD = "broad-operator-token-value"
BROAD_VARIABLES = ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def _factory(tmp_path: Path, monkeypatch, provider: str, **project):
    registry = tmp_path / "start" / "projects.md"
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text("# registry", encoding="utf-8")
    monkeypatch.setenv("HARBOR_PROJECTS_FILE", str(registry))
    monkeypatch.setenv("HARBOR_DB_PATH", str(tmp_path / "start" / "ledger" / "harbor.db"))
    if provider == "claude":
        from test_github_transport import claude_production
        (_, _, factory), db = claude_production(tmp_path, monkeypatch, **project)
        return factory, db
    cfg = ProjectConfig(name="SampleProject", linear_project_slug="sample", repo_path=tmp_path,
                        workflow_path=str(config(tmp_path)), install_command="none",
                        registry_path=registry, builder_provider=provider,
                        github_repository="owner/repo", **project)
    db = HarborDB(tmp_path / "state.db")
    _, _, factory = cli.build_production_dispatcher(cfg, db, worktree_manager=object())
    return factory, db


def _export_broad(monkeypatch) -> None:
    for name in BROAD_VARIABLES:
        monkeypatch.setenv(name, BROAD)


def _builder_env(tmp_path: Path, monkeypatch, provider: str, *, project_token: str | None, **project):
    # claude_production exports its own GITHUB_TOKEN; re-export the broad one after it.
    if project_token is not None:
        monkeypatch.setenv("SAMPLE_GITHUB_TOKEN", project_token)
    factory, db = _factory(tmp_path, monkeypatch, provider, **project)
    try:
        worktree = tmp_path / "wt"
        worktree.mkdir(exist_ok=True)
        return factory(worktree, Wake(ticket={"identifier": "SAMPLE-1"}, action="build")).environment()
    finally:
        db.close()


def _child_agent_env(env: dict[str, str]) -> str:
    """What a child agent sees: a process the builder starts, which starts another."""

    result = subprocess.run(["/bin/sh", "-c", "/bin/sh -c env"], env=env, capture_output=True, text=True,
                            timeout=30, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_a_broad_token_never_reaches_builders_when_the_project_names_its_own(
        tmp_path: Path, monkeypatch, provider: str) -> None:
    # The operator starts Harbor with every broad variable exported, before and
    # after the project's token is resolved.
    _export_broad(monkeypatch)
    monkeypatch.setattr("test_github_transport.TOKEN", BROAD, raising=False)
    env = _builder_env(tmp_path, monkeypatch, provider, project_token=NARROW,
                       github_token_env="SAMPLE_GITHUB_TOKEN")
    assert env["SAMPLE_GITHUB_TOKEN"] == NARROW
    for name in BROAD_VARIABLES:
        assert name not in env, name
    assert BROAD not in env.values()
    child = _child_agent_env(env)
    assert f"SAMPLE_GITHUB_TOKEN={NARROW}" in child
    assert BROAD not in child
    for name in BROAD_VARIABLES:
        assert f"\n{name}=" not in f"\n{child}", name


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_an_unset_project_token_fails_closed_without_handing_builders_a_broad_one(
        tmp_path: Path, monkeypatch, provider: str) -> None:
    _export_broad(monkeypatch)
    monkeypatch.setattr("test_github_transport.TOKEN", BROAD, raising=False)
    # A GitHub project refuses to start builders at all.
    with pytest.raises(ValueError, match="export SAMPLE_GITHUB_TOKEN") as refused:
        _builder_env(tmp_path, monkeypatch, provider, project_token=None, github_token_env="SAMPLE_GITHUB_TOKEN")
    assert "GITHUB_TOKEN" not in str(refused.value).replace("SAMPLE_GITHUB_TOKEN", "")
    # The environment start resolves removes the project variable and every broad one.
    registry = tmp_path / "start" / "projects.md"
    cfg = ProjectConfig(name="SampleProject", linear_project_slug="sample", repo_path=tmp_path,
                        workflow_path=str(config(tmp_path / "linear-only")), install_command="none",
                        registry_path=registry, builder_provider=provider, builder_model="claude-sonnet-5-5",
                        github_token_env="SAMPLE_GITHUB_TOKEN")
    variables = cli._builder_environment(cfg).variables()
    for name in ("SAMPLE_GITHUB_TOKEN", *BROAD_VARIABLES):
        assert name in variables and variables[name] is None, name


def test_a_linear_only_builder_with_an_unset_project_token_sees_no_broad_token(tmp_path: Path, monkeypatch) -> None:
    # Without github_repository, start runs builders even with no token; they
    # still must not get the operator's broad one.
    _export_broad(monkeypatch)
    registry = tmp_path / "start" / "projects.md"
    registry.parent.mkdir(parents=True)
    registry.write_text("# registry", encoding="utf-8")
    monkeypatch.setenv("HARBOR_DB_PATH", str(tmp_path / "start" / "ledger" / "harbor.db"))
    cfg = ProjectConfig(name="SampleProject", linear_project_slug="sample", repo_path=tmp_path,
                        workflow_path=str(config(tmp_path)), install_command="none",
                        registry_path=registry, builder_provider="codex", github_token_env="SAMPLE_GITHUB_TOKEN")
    db = HarborDB(tmp_path / "state.db")
    try:
        _, _, factory = cli.build_production_dispatcher(cfg, db, worktree_manager=object())
        worktree = tmp_path / "wt"
        worktree.mkdir()
        env = factory(worktree, Wake(ticket={"identifier": "SAMPLE-1"}, action="build")).environment()
    finally:
        db.close()
    assert "SAMPLE_GITHUB_TOKEN" not in env
    for name in BROAD_VARIABLES:
        assert name not in env, name
    assert BROAD not in _child_agent_env(env)
    # The REST helper is still told the project's variable, never a broad one.
    assert env["HARBOR_GITHUB_TOKEN_ENV"] == "SAMPLE_GITHUB_TOKEN"


def test_a_project_that_names_github_token_keeps_it_and_drops_the_others(tmp_path: Path, monkeypatch) -> None:
    _export_broad(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", NARROW)
    env = _builder_env(tmp_path, monkeypatch, "codex", project_token=None, github_token_env="GITHUB_TOKEN")
    assert env["GITHUB_TOKEN"] == NARROW
    for name in ("GH_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
        assert name not in env, name


def test_without_github_token_env_builders_keep_the_previous_variables(tmp_path: Path, monkeypatch) -> None:
    # Unchanged behaviour for a project that names no variable.
    monkeypatch.setenv("GITHUB_TOKEN", BROAD)
    monkeypatch.setenv("GH_TOKEN", "alias-value")
    env = _builder_env(tmp_path, monkeypatch, "codex", project_token=None)
    assert env["GITHUB_TOKEN"] == BROAD and env["GH_TOKEN"] == "alias-value"


def _doctor_token_line(result) -> str:
    return next(line for line in result.stdout.splitlines() if line.startswith("Builder PATH: "))


def test_doctor_names_only_the_configured_variable(tmp_path: Path) -> None:
    from test_github_transport import run_doctor

    ready = tmp_path / "ready"
    ready.mkdir()
    result = run_doctor(ready, "codex", None, registry={"github_token_env": "SAMPLE_GITHUB_TOKEN"},
                        github_env={"SAMPLE_GITHUB_TOKEN": "dummy-token-value", "GITHUB_TOKEN": "dummy-token-value"})
    line = _doctor_token_line(result)
    assert line.endswith("GitHub token variable: SAMPLE_GITHUB_TOKEN (value not shown)"), result.stdout
    assert "GITHUB_TOKEN (" not in line.replace("SAMPLE_GITHUB_TOKEN", "")

    unset = tmp_path / "unset"
    unset.mkdir()
    result = run_doctor(unset, "codex", None, registry={"github_token_env": "SAMPLE_GITHUB_TOKEN"},
                        github_env={"GITHUB_TOKEN": "dummy-token-value"})
    line = _doctor_token_line(result)
    assert line.endswith("GitHub token variable: SAMPLE_GITHUB_TOKEN (not set)"), result.stdout
    assert "GITHUB_TOKEN" not in line.replace("SAMPLE_GITHUB_TOKEN", "")
    assert result.returncode != 0

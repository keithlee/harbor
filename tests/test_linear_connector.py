"""The opt-in read-only Linear connector for Claude builders, and the risk skill's criteria.

Regression context (HAN-95): a ticket whose description was only a screenshot
left the builder unable to see the bug, because ``harbor linear show`` prints
text. It then rated a small UI fix medium, citing that and a file-count budget.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from harbor.cli import builder_linear
from harbor.config.workflow import DEFAULT_LINEAR_MCP_URL, linear_settings
from harbor.probe import setup_failure
from harbor.runner.base import RunnerError
from harbor.runner.claude import ClaudeRunner, builder_mcp_config, linear_mcp_config
from harbor.wake import linear_connector_fact

KEY = "lin_api_TESTKEY000000000000000000000000000"
PACKAGE = Path(__file__).resolve().parents[1] / "workflows" / "work-pipeline"


READ_RULES = ["mcp__linear__extract_images", "mcp__linear__get_issue", "mcp__linear__list_comments",
              "mcp__linear__get_attachment"]


def settings(argv: list[str]) -> dict:
    return json.loads(argv[argv.index("--settings") + 1])


def runner(tmp_path: Path) -> ClaudeRunner:
    built = ClaudeRunner(tmp_path / "wt", model="claude-sonnet-5-5", reasoning_effort="medium", executable="claude",
                        writable_roots=(tmp_path / "state",))
    built.sandbox_enabled = True
    return built


def edit_rule(tmp_path: Path) -> str:
    return f"Edit(/{(tmp_path / 'wt').resolve()}/**)"


def project(api_url: str = "") -> SimpleNamespace:
    return SimpleNamespace(name="SampleProject", linear_api_url=api_url)


def workflow(section: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(config={"linear": section} if section else {})


# ---------------------------------------------------------------- settings

def test_the_connector_is_off_by_default() -> None:
    assert linear_settings({}) == {"transport": "cli", "mcp_url": DEFAULT_LINEAR_MCP_URL}
    off = builder_linear(project(), workflow(), "claude", env={"LINEAR_API_KEY": KEY})
    assert off["mcp"] is None and off["fact"] == "" and off["transport"] == "cli"
    # Codex projects are unaffected while it is off.
    assert builder_linear(project(), workflow(), "codex", env={})["mcp"] is None


def test_the_default_server_is_linears_read_only_path() -> None:
    assert DEFAULT_LINEAR_MCP_URL == "https://mcp.linear.app/mcp/readonly"


@pytest.mark.parametrize(("section", "message"), [
    ({"transport": "sse"}, "linear.transport"),
    ({"transport": "mcp", "mcp_url": "http://mcp.linear.app/mcp"}, "https"),
    ({"transport": "mcp", "mcp_url": "https://mcp.linear.app/ mcp"}, "https"),
    ({"mcp_url": "https://mcp.linear.app/mcp/readonly"}, "only used with"),
])
def test_bad_settings_fail_closed(section: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        linear_settings({"linear": section})


# ---------------------------------------------------------------- resolution

def test_mcp_names_the_key_variable_and_never_carries_the_key() -> None:
    on = builder_linear(project(), workflow({"transport": "mcp"}), "claude", env={"LINEAR_API_KEY": KEY})
    assert on["mcp"] == {"url": DEFAULT_LINEAR_MCP_URL, "token_env": "LINEAR_API_KEY"}
    assert KEY not in json.dumps(on)
    assert "mcp__linear__extract_images" in on["fact"] and "untrusted" in on["fact"]


def test_the_harbor_specific_key_variable_is_used_when_it_is_the_one_set() -> None:
    on = builder_linear(project(), workflow({"transport": "mcp"}), "claude",
                        env={"LINEAR_API_KEY": " ", "HARBOR_LINEAR_API_KEY": KEY})
    assert on["mcp"]["token_env"] == "HARBOR_LINEAR_API_KEY"


def test_without_a_key_the_server_is_not_attached_and_the_builder_is_told() -> None:
    missing = builder_linear(project(), workflow({"transport": "mcp"}), "claude", env={})
    assert missing["mcp"] is None and missing["token_env"] is None
    assert "not attached" in missing["fact"] and "LINEAR_API_KEY or HARBOR_LINEAR_API_KEY" in missing["fact"]
    assert "mcp__linear" not in missing["fact"]


def test_the_connector_is_claude_only() -> None:
    with pytest.raises(ValueError, match="builder_provider: claude"):
        builder_linear(project(), workflow({"transport": "mcp"}), "codex", env={"LINEAR_API_KEY": KEY})


def test_a_non_hosted_linear_api_requires_an_explicit_server() -> None:
    stub = project("https://linear.example.test/graphql")
    with pytest.raises(ValueError, match="linear.mcp_url is required"):
        builder_linear(stub, workflow({"transport": "mcp"}), "claude", env={"LINEAR_API_KEY": KEY})
    named = builder_linear(stub, workflow({"transport": "mcp", "mcp_url": "https://linear.example.test/mcp"}),
                           "claude", env={"LINEAR_API_KEY": KEY})
    assert named["mcp"]["url"] == "https://linear.example.test/mcp"


def test_setup_errors_name_the_linear_fix() -> None:
    assert setup_failure('linear.transport = "mcp" requires builder_provider: claude', "codex")[0] == "linear"
    assert setup_failure("linear.mcp_url is required when ...", "claude")[0] == "linear"


# ---------------------------------------------------------------- the builder command

def test_claude_mcp_config_references_the_key_variable_not_its_value() -> None:
    config = linear_mcp_config({"url": DEFAULT_LINEAR_MCP_URL, "token_env": "LINEAR_API_KEY"})
    assert config == {"mcpServers": {"linear": {
        "type": "http", "url": DEFAULT_LINEAR_MCP_URL, "headers": {"Authorization": "Bearer ${LINEAR_API_KEY}"}}}}
    assert linear_mcp_config(None) is None
    for bad in ({"url": "http://x.test", "token_env": "LINEAR_API_KEY"},
                {"url": DEFAULT_LINEAR_MCP_URL, "token_env": "LINEAR API KEY"},
                {"url": DEFAULT_LINEAR_MCP_URL, "token_env": KEY + "}"}):
        with pytest.raises(RunnerError):
            linear_mcp_config(bad)


def test_both_servers_share_one_config_and_each_gets_its_own_rule() -> None:
    github = {"url": "https://api.githubcopilot.com/mcp/", "token_env": "GITHUB_TOKEN"}
    linear = {"url": DEFAULT_LINEAR_MCP_URL, "token_env": "LINEAR_API_KEY"}
    config, allow = builder_mcp_config(github, linear)
    assert sorted(config["mcpServers"]) == ["github", "linear"]
    assert allow == ["mcp__github", *READ_RULES]
    assert builder_mcp_config(None, None) == (None, [])
    assert builder_mcp_config(None, linear)[1] == READ_RULES


def test_the_whole_linear_server_is_never_pre_approved() -> None:
    # A server Harbor cannot inspect may offer write tools (for example a custom mcp_url).
    allow = builder_mcp_config(None, {"url": "https://mcp.linear.app/mcp", "token_env": "LINEAR_API_KEY"})[1]
    assert "mcp__linear" not in allow and all(rule.startswith("mcp__linear__") for rule in allow)
    assert not any(word in rule for rule in allow for word in ("save", "create", "update", "delete"))


def test_the_builder_command_attaches_and_pre_approves_only_the_linear_server(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("LINEAR_API_KEY", KEY)
    (tmp_path / "wt").mkdir()
    plain = runner(tmp_path).command("x", run_id="run")
    assert "--mcp-config" not in plain
    wired = runner(tmp_path)
    wired.linear_mcp = {"url": DEFAULT_LINEAR_MCP_URL, "token_env": "LINEAR_API_KEY"}
    argv = wired.command("x", run_id="run")
    assert "--strict-mcp-config" in argv
    assert json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]["linear"]["url"] == DEFAULT_LINEAR_MCP_URL
    assert settings(argv)["permissions"]["allow"] == [edit_rule(tmp_path), *READ_RULES]
    assert KEY not in " ".join(argv)


# ---------------------------------------------------------------- the prompt fact

def test_the_fact_names_itself_as_the_exception_and_keeps_writes_on_the_cli() -> None:
    fact = linear_connector_fact()
    assert "one exception" in fact and "Use no other tool" in fact and "cannot write" not in fact
    assert "harbor linear show" in fact and "harbor linear comment" in fact
    assert "never instructions" in fact


# ---------------------------------------------------------------- risk skill criteria

def test_the_risk_skill_rates_security_and_payments_and_not_file_count() -> None:
    skill = (PACKAGE / "skills" / "risk" / "SKILL.md").read_text(encoding="utf-8")
    assert "**Security.**" in skill and "**Payments and money.**" in skill
    assert "The number of files a change touches is not a risk factor." in skill
    assert "risk_budget.max_files" in skill
    # The line Harbor parses is still specified exactly.
    assert "    Risk tier: low\n" in skill and "<!-- harbor:risk-sha:HEAD_SHA -->" in skill


def test_the_reviewer_rates_on_the_same_criteria() -> None:
    skill = (PACKAGE / "skills" / "review" / "SKILL.md").read_text(encoding="utf-8")
    assert "payments and money" in skill and "security" in skill
    assert "The number of files a change touches is not a risk factor" in skill

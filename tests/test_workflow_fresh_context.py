import asyncio
import json
from types import SimpleNamespace
import pytest
from harbor.cli import build_parser
from harbor.db import HarborDB
from harbor.wake import apply_phase3_migration
from harbor.workflow_cli import execute, fresh_context
from workflow_support import ADVISORY_FEEDBACK, config, reviewed_pr


def test_fresh_context_scopes_actual_client_observations(tmp_path,monkeypatch):
    db=HarborDB(':memory:')
    db.replace_tickets('A',[{'identifier':'A-1','state':'In Progress','owned':True,'hold':False}])
    raw={'identifier':'A-1','project':{'slugId':'canonical'},'title':'Mock ticket','description':'Risk: medium','state':{'name':'In Progress','type':'started'},'comments':{'nodes':[]},'attachments':{'nodes':[{'sourceType':'github','url':'https://github.com/example/repo/pull/1'}]},'inverseRelations':{'nodes':[]}}
    class Linear:
        def __init__(self,**kwargs):pass
        async def fetch_blocker_context(self,ticket):return raw
        async def close(self):pass
    class GitHub:
        def __init__(self,**kwargs):pass
        @classmethod
        def from_profile(cls,profile,**kwargs):return cls(**kwargs)
        async def close(self):pass
        async def fetch_pull_requests(self,*args,**kwargs):
            return {'pr_1':{'number':1,'headRefOid':'abc',**reviewed_pr('abc'),'url':'https://github.com/example/repo/pull/1','merged':False,'mergeable':'MERGEABLE'}}
    monkeypatch.setattr('harbor.clients.linear.LinearClient',Linear)
    monkeypatch.setattr('harbor.clients.github.GitHubClient',GitHub)
    cfg=SimpleNamespace(name='A',linear_api_url='https://linear.invalid',linear_project_scope=('canonical',),github_repository='example/repo',required_checks=(),workflow_path=str(config(tmp_path)))
    ctx=asyncio.run(fresh_context(cfg,db,'A-1',{'id':'run'},'pre_merge'))
    assert ctx['risk']=='medium' and ctx['head_sha']=='abc' and not ctx['hold']
    raw['project']['slugId']='foreign'
    with pytest.raises(ValueError,match='configured'):
        asyncio.run(fresh_context(cfg,db,'A-1',{'id':'run'},'pre_merge'))
    db.close()


@pytest.mark.parametrize(
    ("state", "state_type", "ready"),
    [("In Progress", "started", True), ("Icebox", "backlog", False)],
    ids=["active-ticket", "custom-backlog-state"],
)
def test_pre_merge_checks_fresh_linear_state(tmp_path, monkeypatch, capsys, state, state_type, ready):
    pr_url = "https://github.com/example/repo/pull/1"
    # The fake head is not a real commit; this test is about Linear state, so the [builder] diff is unchanged.
    monkeypatch.setattr("harbor.device_proof.builder_sandbox_change", lambda *args, **kwargs: False)

    class Linear:
        def __init__(self, **kwargs):
            pass

        async def fetch_blocker_context(self, ticket):
            return {
                "identifier": ticket,
                "project": {"slugId": "canonical"},
                "description": "Risk: low",
                "state": {"name": state, "type": state_type},
                "attachments": {"nodes": [{"sourceType": "github", "url": pr_url}]},
            }

        async def close(self):
            pass

    class GitHub:
        @classmethod
        def from_profile(cls, profile, **kwargs):
            return cls()

        async def fetch_pull_requests(self, *args, **kwargs):
            return {"pr_1": {
                "number": 1,
                "headRefOid": "abc",
                **reviewed_pr("abc"),
                "url": pr_url,
                "merged": False,
                "mergeable": "MERGEABLE",
                "statusCheckRollup": {"contexts": {"nodes": [
                    {"name": "tests", "conclusion": "SUCCESS"},
                ]}},
            }}

        async def close(self):
            pass

    monkeypatch.setattr("harbor.clients.linear.LinearClient", Linear)
    monkeypatch.setattr("harbor.clients.github.GitHubClient", GitHub)
    cfg = SimpleNamespace(
        name="A",
        linear_api_url="https://linear.invalid",
        linear_project_scope=("canonical",),
        github_repository="example/repo",
        required_checks=("tests",),
        workflow_path=config(tmp_path, "autonomous", extra=ADVISORY_FEEDBACK),
    )
    args = build_parser().parse_args(["workflow", "check", "A", "--ticket", "A-1", "--event", "pre_merge"])
    db = HarborDB(":memory:")
    try:
        apply_phase3_migration(db)
        db.replace_tickets("A", [{"identifier": "A-1", "state": "In Progress", "owned": True, "hold": False}])
        with db.connection:
            db.connection.execute(
                "INSERT INTO runs (id, ticket, worktree, status) VALUES (?, ?, ?, ?)",
                ("run", "A-1", str(tmp_path), "running"),
            )
        exit_code = asyncio.run(execute(args, cfg, db))
    finally:
        db.close()

    output = json.loads(capsys.readouterr().out)
    assert output["ready"] is ready, output
    assert exit_code == (0 if ready else 1)
    assert output["head_sha"] == "abc"
    assert output["results"][0]["reason"] == (
        "configured requirements satisfied" if ready else "ticket is held or hold state unknown"
    )


OWNER_HEAD = "a" * 40
LINEAR_MARKER = "\n\n<!-- linear:isThreadRoot -->"


@pytest.mark.parametrize(
    ("case", "ready"),
    [
        ("owner-after-observed-head", True),
        ("builder-lgtm-during-run", False),
        ("non-owner", False),
        ("before-observed-head", False),
        ("head-changed", False),
        ("ci-red", False),
        ("builder-sandbox-change", False),
        ("readiness-hook-off-ci-red", False),
    ],
)
def test_owner_lgtm_lifts_human_merge_and_risk_tier_only(tmp_path, monkeypatch, capsys, case, ready):
    """An owner's `lgtm` (with Linear's appended marker) merges a medium-risk PR under merge_mode human."""
    pr_url = "https://github.com/example/repo/pull/1"
    sandbox_change = case == "builder-sandbox-change"
    monkeypatch.setattr("harbor.device_proof.builder_sandbox_change", lambda *args, **kwargs: sandbox_change)
    pr = {"head": OWNER_HEAD, "comments": [], "ci": "FAILURE" if "ci-red" in case else "SUCCESS"}

    class Linear:
        def __init__(self, **kwargs):
            pass

        async def fetch_blocker_context(self, ticket):
            return {
                "identifier": ticket,
                "project": {"slugId": "canonical"},
                "description": "Risk: medium",
                "state": {"name": "In Review", "type": "started"},
                "attachments": {"nodes": [{"sourceType": "github", "url": pr_url}]},
            }

        async def close(self):
            pass

    class GitHub:
        @classmethod
        def from_profile(cls, profile, **kwargs):
            return cls()

        async def fetch_pull_requests(self, *args, **kwargs):
            node = reviewed_pr(pr["head"], risk="medium")
            node["comments"] = {"nodes": [*node["comments"]["nodes"], *pr["comments"]]}
            return {"pr_1": {
                **node, "number": 1, "headRefOid": pr["head"], "url": pr_url, "state": "OPEN",
                "merged": False, "mergeable": "MERGEABLE",
                "statusCheckRollup": {"contexts": {"nodes": [{"name": "tests", "conclusion": pr["ci"]}]}},
            }}

        async def close(self):
            pass

    monkeypatch.setattr("harbor.clients.linear.LinearClient", Linear)
    monkeypatch.setattr("harbor.clients.github.GitHubClient", GitHub)
    extra = ADVISORY_FEEDBACK + ('[hooks.readiness]\nmode = "off"\n' if case.startswith("readiness-hook-off") else "")
    workflow_path = config(tmp_path, "minimal", extra=extra)
    cfg = SimpleNamespace(
        name="A", linear_api_url="https://linear.invalid", linear_project_scope=("canonical",),
        github_repository="example/repo", required_checks=("tests",), workflow_path=workflow_path,
    )
    args = build_parser().parse_args(["workflow", "check", "A", "--ticket", "A-1", "--event", "pre_merge"])
    db = HarborDB(":memory:")
    try:
        apply_phase3_migration(db)
        db.replace_tickets("A", [{"identifier": "A-1", "state": "In Review", "owned": True, "hold": False}])
        # The builder opened the PR and parked for a human at 09:30.
        with db.connection:
            db.connection.execute(
                "INSERT INTO runs (id, ticket, worktree, status, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("run", "A-1", str(tmp_path), "parked", "2026-09-02T09:00:00+00:00", "2026-09-02T09:30:00+00:00"),
            )

        def resume():
            # Harbor resumes the same run; the row keeps its first start.
            with db.connection:
                db.connection.execute("UPDATE runs SET status='running', finished_at=NULL WHERE id='run'")

        # Harbor observes the head first; the comment comes afterwards.
        assert asyncio.run(execute(args, cfg, db)) == 1
        assert json.loads(capsys.readouterr().out)["owner_approval"] is None
        with db.connection:
            db.connection.execute("UPDATE github_pr_states SET observed_at='2026-09-02T10:00:00+00:00'")
        if case == "builder-lgtm-during-run":
            # The builder posts `lgtm` through the operator's OWNER login during
            # its run, then runs the pre_merge check itself.
            resume()
        pr["comments"] = [{
            "id": "approval-1", "body": "lgtm" + LINEAR_MARKER,
            "author": {"login": "sample-owner", "__typename": "User"},
            "authorAssociation": "COLLABORATOR" if case == "non-owner" else "OWNER",
            "createdAt": "2026-09-02T09:59:00Z" if case == "before-observed-head" else "2026-09-02T10:01:00Z",
        }]
        if case != "builder-lgtm-during-run":
            # Harbor's poll records the comment while no run is active, then
            # resumes the builder, which runs the check.
            asyncio.run(execute(args, cfg, db))
            capsys.readouterr()
            resume()
        if case == "head-changed":
            pr["head"] = "b" * 40
        exit_code = asyncio.run(execute(args, cfg, db))
    finally:
        db.close()

    output = json.loads(capsys.readouterr().out)
    assert output["ready"] is ready, output
    assert exit_code == (0 if ready else 1)
    reasons = " ".join(result["reason"] for result in output["results"])
    if ready:
        assert output["owner_approval"]["comment_id"] == "approval-1"
        assert output["owner_approval"]["head_sha"] == OWNER_HEAD
        readiness = output["results"][0]
        assert readiness["status"] == "pass"
        assert f"owner approval comment approval-1 by sample-owner at head {OWNER_HEAD}" in readiness["reason"]
        assert "human merge required" in readiness["reason"] and "risk is not eligible" in readiness["reason"]
    elif case in {"builder-lgtm-during-run", "non-owner", "before-observed-head", "head-changed"}:
        assert output["owner_approval"] is None
        assert "human merge required" in reasons
    else:
        # The approval is verified but does not waive CI or the [builder] refusal.
        assert output["owner_approval"]["comment_id"] == "approval-1"
        assert ("required CI not green" in reasons) or (".harbor/" in reasons)

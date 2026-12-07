"""``[recovery] resume_on_setup_change``: a set-up change resumes a builder blocked on a set-up fault, once."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from harbor import setup_change
from harbor.config.workflow import load_workflow
from harbor.poll.linear_poller import PollResult
from harbor.runner.quota import bind_runner_identity
from harbor.setup_change import Setup
from harbor.supervisor import Supervisor, WorktreeDispatcher

from test_first_mate_recovery import HAN86, Linear, Mate, Poller, add_ticket, iso, ledger
from workflow_support import config

ON = "[recovery]\nresume_on_setup_change = true\n"
BLOCKED = {**HAN86, "summary": "The harbor CLI was refused.",
           "blocker": {"kind": "env_blocker", "question": "May this run use the harbor CLI?"}}
OLD, NEW, NEWER = Setup("config-1", "build-1"), Setup("config-2", "build-1"), Setup("config-2", "build-2")


def identify(db, *run_ids):
    """Record the provider each run's session belongs to, as a real builder launch does."""
    for run_id in run_ids:
        bind_runner_identity(db.connection, run_id, "codex", "test-model", "medium")


class Notices:
    def __init__(self):
        self.sent: list[str] = []

    def notify(self, text):
        self.sent.append(text)


class Harness:
    """The real supervisor over a real ledger; only the builder resume is a recording fake."""

    def __init__(self, tmp_path, *, final=BLOCKED, workflow=ON, shadow=False, ticket=None, mate_answer=None, db=None):
        self.db = db if db is not None else ledger(tmp_path, final=final)   # ``db``: a restart over the same ledger
        identify(self.db, "run-HAN-86")
        if db is None and isinstance(final.get("blocker"), dict):
            self.db.record_escalation("HAN-86", "run-HAN-86", final["blocker"]["kind"], final["blocker"]["question"], 2)
        self.setup = OLD
        loaded = load_workflow(config(tmp_path, extra=workflow))
        dispatcher = WorktreeDispatcher(SimpleNamespace(), lambda *a: None, db=self.db, project="Demo", ticket_scope=ticket)
        dispatcher.workflow = loaded
        self.mate = Mate(mate_answer or {"action": "wait", "reason": "nothing to do"})
        self.linear, self.notices = Linear(), Notices()
        ladder = SimpleNamespace(first_mate=self.mate, linear=self.linear, workflow=loaded)
        self.supervisor = Supervisor(Poller(), db=self.db, dispatcher=dispatcher, unblock_ladder=ladder, ticket=ticket,
                                     notifier=self.notices, shadow=shadow, setup_state=lambda workflow: self.setup)
        self.resumed: list[tuple[str, str]] = []
        self.launches = True   # whether the fake builder starts (calls before_launch)
        self.result = True     # what resume_session returns

        async def resume_session(run_id, prompt, *, before_launch=None):
            if self.launches and before_launch is not None:
                before_launch()
            self.resumed.append((run_id, prompt))
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

        self.supervisor.resume_session = resume_session

    def poll(self, *, first_mate=False):
        """One pass of the set-up step over the tickets the ledger holds, then wait for its resumes."""

        async def run():
            observation = PollResult(tuple(self.db.tickets("Demo")), "snapshot", True, ())
            self.supervisor.last_result = observation
            self.supervisor.linear_healthy = True
            await self.supervisor._resume_after_setup_change(observation)
            if first_mate:
                await self.supervisor._monitor_blocked(observation)
            await self.supervisor._drain_recoveries()
        asyncio.run(run())

    def rows(self):
        return [tuple(row) for row in self.db.connection.execute(
            "SELECT run_id, what, outcome FROM setup_resumes ORDER BY run_id")]

    def tables(self):
        return {row[0] for row in self.db.connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# --------------------------------------------------------------------------
# The setting
# --------------------------------------------------------------------------

def test_the_setting_is_off_when_absent_and_must_be_a_boolean(tmp_path):
    assert setup_change.enabled(load_workflow(config(tmp_path / "off")).config) is False
    assert setup_change.enabled(load_workflow(config(tmp_path / "on", extra=ON)).config) is True
    assert setup_change.enabled(None) is False
    with pytest.raises(ValueError, match="recovery.resume_on_setup_change must be true or false"):
        load_workflow(config(tmp_path / "bad", extra='[recovery]\nresume_on_setup_change = "yes"\n'))


def test_off_by_default_nothing_is_resumed_or_recorded(tmp_path):
    harness = Harness(tmp_path, workflow="")
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert harness.resumed == [] and harness.notices.sent == [] and harness.linear.comments == []
    assert not {"setup_state", "setup_resumes"} & harness.tables()
    harness.db.close()


# --------------------------------------------------------------------------
# Observing the set-up
# --------------------------------------------------------------------------

def test_the_first_observation_is_a_baseline_and_a_later_difference_is_a_change(tmp_path):
    db = ledger(tmp_path)
    connection = db.connection
    start = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
    assert setup_change.observe(connection, "Demo", OLD, now=start) is None
    assert setup_change.observe(connection, "Demo", OLD, now=start + timedelta(minutes=1)) is None

    change = setup_change.observe(connection, "Demo", NEW, now=start + timedelta(hours=1))
    assert (change.setup, change.what, change.at) == (NEW, "the project configuration", start + timedelta(hours=1))
    # The same set-up later still reports that change, at the time it was first seen (a restart loses nothing).
    again = setup_change.observe(connection, "Demo", NEW, now=start + timedelta(hours=5))
    assert (again.setup, again.what, again.at) == (NEW, "the project configuration", start + timedelta(hours=1))

    upgraded = setup_change.observe(connection, "Demo", NEWER, now=start + timedelta(hours=6))
    assert upgraded.what == "the installed Harbor" and upgraded.at == start + timedelta(hours=6)
    both = setup_change.observe(connection, "Demo", OLD, now=start + timedelta(hours=7))
    assert both.what == "the project configuration and the installed Harbor"
    # Projects are tracked separately.
    assert setup_change.observe(connection, "Other", NEW, now=start) is None
    db.close()


def test_the_harbor_build_is_a_stable_digest_of_the_installed_sources(monkeypatch):
    build = setup_change.harbor_build()
    assert len(build) == 64 and build == setup_change.harbor_build()
    monkeypatch.setattr("harbor.probe.config_digest", lambda config, workflow: f"digest-of-{config}-{workflow}")
    assert setup_change.current("project", "workflow") == Setup("digest-of-project-workflow", build)


def test_the_cli_computes_the_setup_once_per_workflow_digest(monkeypatch):
    from harbor.cli import _setup_state

    calls = []
    monkeypatch.setattr(setup_change, "current", lambda config, workflow: calls.append(workflow.digest) or Setup(workflow.digest, "b"))
    state = _setup_state("project")
    first, edited = SimpleNamespace(digest="one"), SimpleNamespace(digest="two")
    assert state(first) == state(first) == Setup("one", "b")
    assert state(edited) == Setup("two", "b") and state(edited) == Setup("two", "b")
    assert calls == ["one", "two"]


# --------------------------------------------------------------------------
# Which blockers qualify
# --------------------------------------------------------------------------

@pytest.mark.parametrize("blocker, qualifies", [
    ({"kind": "env_blocker", "question": "May this run use the harbor CLI?"}, True),
    ({"kind": "Missing-Proof-Capability", "question": "No simulator is booted."}, True),
    ({"kind": "github_transport", "question": "The helper cannot reach the API."}, True),
    ({"kind": "product_decision", "question": "Which copy?"}, False),
    ({"kind": "ambiguous_ac", "question": "Which date format?"}, False),
    ({"kind": "conflicting_instruction", "question": "The ticket and the skill disagree."}, False),
    ({"question": "No kind was reported."}, False),
    ({"kind": "env_blocker", "question": "May I run the schema migration?"}, False),    # a sensitive area
    ({"kind": "env_blocker", "question": "This is a user-facing wording choice."}, False),  # reads as a product call
])
def test_only_a_setup_fault_qualifies(blocker, qualifies):
    assert (setup_change.setup_blocker({"status": "blocked", "blocker": blocker}) is not None) is qualifies


def test_a_run_parked_for_a_human_or_without_a_blocker_never_qualifies():
    parked = {"outcome": "parked", "waiting_on": "human", "blocker": {"kind": "env_blocker", "question": "Merge?"}}
    assert setup_change.setup_blocker(parked) is None
    assert setup_change.setup_blocker({"status": "blocked"}) is None
    assert setup_change.setup_blocker({"blocker": "a string"}) is None


def test_only_runs_blocked_before_the_change_are_found(tmp_path):
    db = ledger(tmp_path, final=BLOCKED, finished=120)          # HAN-86 blocked two hours ago
    add_ticket(db, tmp_path, "HAN-90", final=BLOCKED, finished=5)   # blocked five minutes ago
    add_ticket(db, tmp_path, "HAN-91", final=BLOCKED, finished=120, hold=True)
    add_ticket(db, tmp_path, "HAN-92", final=BLOCKED, finished=120)
    add_ticket(db, tmp_path, "HAN-93", final={"status": "waiting"}, status="waiting", finished=120)
    add_ticket(db, tmp_path, "HAN-94", final={**BLOCKED, "blocker": {"kind": "product_decision", "question": "Which?"}},
               finished=120)
    db.connection.execute("UPDATE tickets SET state_type = 'completed' WHERE identifier = 'HAN-92'")  # a closed ticket
    db.connection.commit()
    identify(db, *(f"run-HAN-{number}" for number in (86, 90, 91, 92, 93, 94)))
    hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    change = setup_change.Change(NEW, "the project configuration", hour_ago)

    for number in (86, 90, 91, 92, 93, 94):      # each run is parked on its own open question
        db.record_escalation(f"HAN-{number}", f"run-HAN-{number}", "env_blocker", BLOCKED["blocker"]["question"], 2)
    cases = setup_change.find_cases(db.connection, "Demo", change)
    assert [(case.ticket, case.run_id, case.session_id, case.kind) for case in cases] == [
        ("HAN-86", "run-HAN-86", "native-1", "env_blocker")]
    assert cases[0].question == "May this run use the harbor CLI?" and cases[0].status == "blocked"
    assert setup_change.find_cases(db.connection, "Other", change) == []

    assert setup_change.claim(db.connection, cases[0], change) is True
    assert setup_change.claim(db.connection, cases[0], change) is False       # one resume per change
    assert setup_change.find_cases(db.connection, "Demo", change) == []
    later = setup_change.Change(NEWER, "the installed Harbor", datetime.now(timezone.utc))
    assert [case.ticket for case in setup_change.find_cases(db.connection, "Demo", later)] == ["HAN-86", "HAN-90"]
    db.close()


def test_a_run_with_no_session_or_no_finish_time_is_skipped(tmp_path):
    db = ledger(tmp_path, final=BLOCKED, finished=120)
    change = setup_change.Change(NEW, "the project configuration", datetime.now(timezone.utc))
    db.record_escalation("HAN-86", "run-HAN-86", "env_blocker", BLOCKED["blocker"]["question"], 2)
    # No recorded provider: nothing can rebuild the session, so a resume would start a fresh one.
    assert setup_change.find_cases(db.connection, "Demo", change) == []
    identify(db, "run-HAN-86")
    assert len(setup_change.find_cases(db.connection, "Demo", change)) == 1
    db.connection.execute("UPDATE runs SET finished_at = 'not a time'")
    assert setup_change.find_cases(db.connection, "Demo", change) == []
    db.connection.execute("UPDATE runs SET finished_at = ?, session_id = NULL", (iso(120),))
    assert setup_change.find_cases(db.connection, "Demo", change) == []
    db.close()


# --------------------------------------------------------------------------
# The supervisor step
# --------------------------------------------------------------------------

def test_a_setup_change_resumes_the_blocked_builder_once_without_a_model_call(tmp_path):
    harness = Harness(tmp_path)
    harness.poll()                                   # baseline only
    assert harness.resumed == [] and harness.rows() == []

    harness.setup = NEW
    harness.poll()
    [(run_id, prompt)] = harness.resumed
    assert run_id == "run-HAN-86"
    assert "the project configuration changed" in prompt and "Nobody has answered your question" in prompt
    assert "Re-test only the step that was blocked" in prompt and "report the same blocker again" in prompt
    assert harness.mate.prompts == []                # First Mate's model was not asked
    assert harness.rows() == [("run-HAN-86", "the project configuration", "resumed: the builder is blocked again")]
    [(issue, body)] = harness.linear.comments
    assert issue == "lin-86" and body.startswith("[Harbor set-up change] Resuming the builder for HAN-86.")
    assert "(env_blocker): May this run use the harbor CLI?" in body and "Nobody answered the question" in body
    assert harness.notices.sent == [
        "Harbor resumed HAN-86 after a set-up change (the project configuration changed); "
        "its builder is blocked again and waits for an answer."]

    harness.poll()                                   # the same set-up: nothing more
    harness.poll()
    assert len(harness.resumed) == 1 and len(harness.linear.comments) == 1 and len(harness.notices.sent) == 1

    harness.setup = NEWER                            # Harbor was upgraded: one more resume
    harness.poll()
    assert len(harness.resumed) == 2 and "the installed Harbor changed" in harness.resumed[1][1]
    assert harness.rows() == [("run-HAN-86", "the installed Harbor", "resumed: the builder is blocked again")]
    harness.db.close()


def test_every_attempt_is_commented_and_notified_even_when_a_setup_recurs(tmp_path, monkeypatch):
    """Edit, revert, re-apply: three changes, so three builder turns, each with its comment and its notice."""

    harness = Harness(tmp_path)
    observe, minutes = setup_change.observe, iter(range(1, 99))   # each poll is a minute after the last
    monkeypatch.setattr(setup_change, "observe", lambda connection, project, setup, now=None: observe(
        connection, project, setup, now=now or datetime.now(timezone.utc) + timedelta(minutes=next(minutes))))
    del harness.supervisor.resume_session
    turns = []

    class Runner:
        async def resume(self, run_id, instruction):
            turns.append(instruction)
            return {**BLOCKED, "run_id": run_id}

    harness.supervisor.dispatcher.runner_factory = lambda worktree, wake: Runner()
    harness.supervisor.unblock_ladder, harness.supervisor.linear = None, harness.linear   # the ladder is not under test
    harness.poll()
    for setup in (NEW, OLD, NEW):
        harness.setup = setup
        harness.poll()
    assert len(turns) == 3
    assert len(harness.linear.comments) == 3 and len({body for _, body in harness.linear.comments}) == 3
    assert len(harness.notices.sent) == 3
    harness.db.close()


def test_the_resumed_builder_is_rebuilt_with_the_current_settings(tmp_path):
    """A handle kept from an earlier turn carries the settings it was built with; the resume must not reuse it."""

    harness = Harness(tmp_path)
    del harness.supervisor.resume_session
    settings = {"allowed_domains": ["one.example.com"]}
    launched = []

    class Runner:
        def __init__(self):
            self.allowed_domains = list(settings["allowed_domains"])     # read when the factory builds it

        async def resume(self, run_id, instruction):
            launched.append(self.allowed_domains)
            return {**BLOCKED, "run_id": run_id}

    harness.supervisor.dispatcher.runner_factory = lambda worktree, wake: Runner()
    harness.supervisor.unblock_ladder, harness.supervisor.linear = None, harness.linear
    harness.poll()
    asyncio.run(harness.supervisor.resume_session("run-HAN-86", "an earlier turn"))   # the handle is now retained
    settings["allowed_domains"].append("two.example.com")                             # the operator's live edit
    harness.setup = NEW
    harness.poll()
    assert launched == [["one.example.com"], ["one.example.com", "two.example.com"]]
    harness.db.close()


def test_a_run_that_blocks_again_under_the_new_setup_is_not_resumed_again(tmp_path):
    harness = Harness(tmp_path)
    harness.poll()
    harness.setup = NEW
    harness.poll()
    # The resumed builder re-tested and reported the same blocker: a new finish time, same set-up.
    harness.db.connection.execute("UPDATE runs SET finished_at = ?", (iso(-1),))
    harness.db.connection.execute("DELETE FROM setup_resumes")   # even with the receipt gone
    harness.db.connection.commit()
    harness.poll()
    assert len(harness.resumed) == 1
    harness.db.close()


def test_a_restart_with_a_changed_setup_resumes_a_run_blocked_before_it(tmp_path):
    harness = Harness(tmp_path)
    harness.poll()
    # A new process: nothing in memory, the ledger holds the old set-up, and this one differs.
    restarted = Harness(tmp_path / "restart", db=harness.db)
    restarted.setup = NEWER
    restarted.poll()
    assert [run_id for run_id, _ in restarted.resumed] == ["run-HAN-86"]
    assert "the project configuration and the installed Harbor changed" in restarted.resumed[0][1]
    harness.db.close()


@pytest.mark.parametrize("final", [
    {**BLOCKED, "blocker": {"kind": "product_decision", "question": "Which copy?"}},
    {**BLOCKED, "blocker": {"kind": "conflicting_instruction", "question": "The ticket and the skill disagree."}},
    {**BLOCKED, "blocker": {"kind": "env_blocker", "question": "May I delete the staging database?"}},
    {**BLOCKED, "outcome": "parked", "waiting_on": "human"},
])
def test_a_blocker_a_human_owns_is_never_resumed(tmp_path, final):
    harness = Harness(tmp_path, final=final)
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert harness.resumed == [] and harness.rows() == [] and harness.linear.comments == []
    harness.db.close()


def test_a_question_that_already_has_an_answer_is_left_to_the_answer(tmp_path):
    """The operator answered, but the answer could not be delivered (the set-up was broken): the run is
    still blocked and its escalation is answered. Resuming it with "nobody has answered" would skip the answer."""

    harness = Harness(tmp_path)
    [escalation] = harness.db.open_escalations()
    harness.poll()
    harness.db.update_escalation(escalation["id"], status="answered")
    harness.setup = NEW
    harness.poll()
    assert harness.resumed == [] and harness.rows() == [] and harness.linear.comments == []
    harness.db.close()


def test_a_held_ticket_keeps_its_resume_until_it_is_released(tmp_path):
    harness = Harness(tmp_path)
    harness.poll()
    harness.db.connection.execute("UPDATE tickets SET hold = 1")
    harness.db.connection.commit()
    harness.setup = NEW
    harness.poll()
    assert harness.resumed == [] and harness.rows() == []
    harness.db.connection.execute("UPDATE tickets SET hold = 0")
    harness.db.connection.commit()
    harness.poll()
    assert len(harness.resumed) == 1
    harness.db.close()


def test_a_ticket_the_poll_did_not_observe_or_outside_the_scope_is_left_alone(tmp_path):
    harness = Harness(tmp_path, ticket="HAN-99")     # this supervisor only owns HAN-99
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert harness.resumed == [] and harness.rows() == []
    harness.db.close()

    unobserved = Harness(tmp_path / "unobserved")
    unobserved.poll()
    unobserved.setup = NEW

    async def run():
        empty = PollResult((), "snapshot", True, ())
        unobserved.supervisor.last_result = empty
        unobserved.supervisor.linear_healthy = True
        await unobserved.supervisor._resume_after_setup_change(empty)
        await unobserved.supervisor._drain_recoveries()
    asyncio.run(run())
    assert unobserved.resumed == [] and unobserved.rows() == []
    unobserved.db.close()


def test_shadow_and_unhealthy_supervision_resume_nothing(tmp_path):
    shadow = Harness(tmp_path / "shadow", shadow=True)
    shadow.poll()
    shadow.setup = NEW
    shadow.poll()
    assert shadow.resumed == [] and "setup_state" not in shadow.tables()
    shadow.db.close()

    suspended = Harness(tmp_path / "suspended")
    suspended.poll()
    suspended.setup = NEW
    suspended.supervisor._dispatch_suspended = True
    suspended.poll()
    assert suspended.resumed == []
    suspended.db.close()


def test_an_unavailable_session_is_reported_once_and_not_retried(tmp_path):
    harness = Harness(tmp_path)
    harness.poll()
    harness.setup = NEW
    harness.launches, harness.result = False, False   # no retained session: the builder never starts
    harness.poll()
    harness.poll()
    assert len(harness.resumed) == 1                  # one attempt for this change
    assert harness.linear.comments == []              # nothing announces a resume that did not happen
    assert harness.rows() == [("run-HAN-86", "the project configuration",
                               "not resumed: the retained builder session is not available")]
    assert harness.notices.sent == [
        "Harbor could not resume HAN-86 after a set-up change (the project configuration changed): the retained "
        "builder session is not available. Answer its open escalation to resume it."]
    harness.db.close()


# --------------------------------------------------------------------------
# Through the real runner: a local script stands in for the builder CLI
# --------------------------------------------------------------------------

def real_runner(harness, tmp_path, body=None, *, executable=None):
    """Use Supervisor.resume_session, the real dispatcher and a real CodexRunner on a local script."""

    import sys
    from harbor.runner.codex import CodexRunner

    if executable is None:
        executable = tmp_path / "builder"
        executable.write_text(f"#!{sys.executable}\nimport json, sys\nsys.stdin.read()\n{body}\n")
        executable.chmod(0o755)
    del harness.supervisor.resume_session
    harness.supervisor.dispatcher.runner_factory = lambda worktree, wake: CodexRunner(
        worktree, db=harness.db, ticket="HAN-86", run_id=wake.run_id, executable=str(executable))
    return harness.db.record_escalation("HAN-86", "run-HAN-86", "env_blocker", BLOCKED["blocker"]["question"], 2)["id"]


def run_state(harness):
    return tuple(harness.db.connection.execute("SELECT status, terminal_reason, session_id FROM runs").fetchone())


def test_a_real_builder_that_gets_past_the_fault_closes_its_question(tmp_path):
    harness = Harness(tmp_path)
    final = {"type": "result", "result": {"status": "waiting", "outcome": "no_pr", "waiting_on": "human",
                                         "summary": "the CLI works now", "next_action": "wait", "pr_url": None,
                                         "blocker": None}}
    escalation = real_runner(harness, tmp_path, (
        "print(json.dumps({'type': 'thread.started', 'thread_id': 'native-1'}), flush=True)\n"
        f"print(json.dumps({final!r}), flush=True)"))
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert run_state(harness) == ("waiting", None, "native-1")          # the same session continued
    assert harness.rows() == [("run-HAN-86", "the project configuration", "resumed: the builder got past the blocked step")]
    assert harness.db.open_escalations() == [] and len(harness.linear.comments) == 1
    assert harness.db.connection.execute("SELECT status FROM escalations WHERE id = ?", (escalation,)).fetchone()[0] == "resolved"
    harness.db.close()


def test_a_real_builder_whose_turn_crashes_is_not_recorded_as_past_the_fault(tmp_path):
    harness = Harness(tmp_path)
    escalation = real_runner(harness, tmp_path, "raise SystemExit(1)")
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert run_state(harness)[:2] == ("failed", "unexpected_exit")
    assert harness.rows() == [("run-HAN-86", "the project configuration",
                               "resumed, then failed: the builder's turn ended failed (unexpected_exit)")]
    # The operator's question is still open and answerable; nothing claims the fault is fixed.
    assert [row["id"] for row in harness.db.open_escalations()] == [escalation]
    assert len(harness.linear.comments) == 1                             # the process did start
    assert harness.notices.sent == [
        "Harbor resumed HAN-86 after a set-up change (the project configuration changed), but the builder's turn "
        "ended failed (unexpected_exit). Its escalation is still open."]
    harness.db.close()


def test_a_real_builder_with_no_time_left_is_not_announced_as_resumed(tmp_path):
    harness = Harness(tmp_path)
    escalation = real_runner(harness, tmp_path, "raise SystemExit(0)")
    harness.db.connection.execute("UPDATE runs SET deadline_seconds = 0")
    harness.db.connection.commit()
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert harness.linear.comments == []                                 # no builder process started
    assert harness.rows() == [("run-HAN-86", "the project configuration",
                               "not resumed: the builder did not start (deadline exceeded)")]
    assert [row["id"] for row in harness.db.open_escalations()] == [escalation]
    assert run_state(harness)[:2] == ("failed", "deadline exceeded")     # the attempt ended the run
    assert harness.notices.sent == [
        "HAN-86 builder failed: deadline exceeded. Run /retry HAN-86 to resume the same session.",   # Harbor's own
        "Harbor could not resume HAN-86 after a set-up change (the project configuration changed): the builder did "
        "not start (deadline exceeded). Fix the cause, then /retry HAN-86."]
    harness.db.close()


def test_a_real_builder_that_cannot_be_started_is_not_announced_as_resumed(tmp_path):
    harness = Harness(tmp_path)
    escalation = real_runner(harness, tmp_path, executable=tmp_path / "no-such-builder")
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert harness.linear.comments == []
    [(_, _, outcome)] = harness.rows()
    assert outcome.startswith("not resumed: the builder did not start")
    assert [row["id"] for row in harness.db.open_escalations()] == [escalation]
    assert harness.notices.sent[-1].startswith("Harbor could not resume HAN-86 after a set-up change")
    assert "Resuming the builder" not in " ".join(harness.notices.sent)
    notices = len(harness.notices.sent)
    harness.poll()
    assert len(harness.rows()) == 1 and len(harness.notices.sent) == notices   # one attempt for this change
    harness.db.close()


def test_a_run_with_no_recorded_provider_is_never_given_a_fresh_session(tmp_path):
    """Such a run cannot be rebuilt, and a resume would be delivered into a new session."""

    harness = Harness(tmp_path)
    harness.db.connection.execute("DELETE FROM runner_identity")
    harness.db.connection.commit()
    started = []
    del harness.supervisor.resume_session

    class Runner:
        async def start(self, instruction, *, run_id=None):
            started.append(instruction)
            return {"status": "completed", "outcome": "no_pr", "summary": "fresh", "run_id": run_id}

        async def resume(self, run_id, instruction):
            started.append(instruction)
            return {"status": "completed", "outcome": "no_pr", "summary": "resumed", "run_id": run_id}

    harness.supervisor.dispatcher.runner_factory = lambda worktree, wake: Runner()
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert started == [] and harness.rows() == [] and harness.linear.comments == []
    assert run_state(harness)[2] == "native-1"
    assert "first_mate_recoveries" not in harness.tables()               # no fresh-session recovery was recorded
    harness.db.close()


def test_reverting_a_live_edit_is_a_change_dated_when_harbor_sees_it(tmp_path):
    harness = Harness(tmp_path)
    harness.supervisor._setup_since = datetime.now(timezone.utc) - timedelta(hours=2)   # Harbor started two hours ago
    harness.poll()
    package = harness.supervisor.dispatcher.workflow.package
    original = (package / "workflow.toml").read_text()
    (package / "workflow.toml").write_text(original + "\n# a bad live edit\n")
    harness.setup = NEW
    harness.db.connection.execute("UPDATE runs SET finished_at = ?", (iso(-60),))        # not blocked yet
    harness.db.connection.commit()
    harness.poll()                                    # Harbor sees the edit; nothing is blocked before it
    assert harness.resumed == []
    harness.db.connection.execute("UPDATE runs SET finished_at = ?", (iso(30),))         # blocks under the edit
    harness.db.connection.execute("UPDATE setup_state SET changed_at = ?", (iso(45),))   # (the edit was seen 45 min ago)
    harness.db.connection.commit()
    (package / "workflow.toml").write_text(original)  # the operator reverts it: the start-up workflow again
    harness.setup = OLD
    harness.poll()
    assert [run_id for run_id, _ in harness.resumed] == ["run-HAN-86"]
    harness.db.close()


def test_a_ticket_held_while_the_resume_was_being_prepared_is_not_resumed(tmp_path):
    harness = Harness(tmp_path)
    harness.poll()
    harness.setup = NEW
    original = harness.supervisor.resume_session

    async def hold_then_resume(run_id, prompt, *, before_launch=None):
        harness.db.connection.execute("UPDATE tickets SET hold = 1")
        harness.db.connection.commit()
        harness.supervisor.last_result = PollResult(tuple(harness.db.tickets("Demo")), "snapshot", True, ())
        return await original(run_id, prompt, before_launch=before_launch)

    harness.supervisor.resume_session = hold_then_resume
    harness.poll()
    assert harness.resumed == [] and harness.linear.comments == []
    assert harness.rows()[0][2].startswith("not resumed: the ticket was no longer eligible")
    harness.db.close()


def test_first_mate_is_not_asked_about_a_run_the_setup_step_is_resuming(tmp_path):
    harness = Harness(tmp_path, mate_answer={"action": "resume", "instruction": "try again", "reason": "guess"})
    harness.poll()
    harness.setup = NEW
    release = asyncio.Event()
    started = []

    async def slow_resume(run_id, prompt, *, before_launch=None):
        before_launch()
        started.append(run_id)
        await release.wait()
        return True

    harness.supervisor.resume_session = slow_resume

    async def run():
        observation = PollResult(tuple(harness.db.tickets("Demo")), "snapshot", True, ())
        harness.supervisor.last_result = observation
        harness.supervisor.linear_healthy = True
        await harness.supervisor._resume_after_setup_change(observation)
        await asyncio.sleep(0)                       # let the resume task start its builder
        await harness.supervisor._monitor_blocked(observation)
        asked = list(harness.mate.prompts)
        release.set()
        await harness.supervisor._drain_recoveries()
        return asked

    assert asyncio.run(run()) == [] and started == ["run-HAN-86"]
    harness.db.close()


def real_resume(harness, status):
    """Use Supervisor.resume_session itself, with a runner that ends its turn in ``status``."""

    del harness.supervisor.resume_session
    resumed = []

    class Runner:
        async def resume(self, run_id, instruction):
            resumed.append((run_id, instruction))
            # A real runner records its own turn, and its final result, in the ledger.
            final = BLOCKED if status == "blocked" else {"status": status, "outcome": "no_pr", "summary": "continuing"}
            harness.db.connection.execute("UPDATE runs SET status = ?, finished_at = ?, final_json = ? WHERE id = ?",
                                          (status, iso(0), json.dumps(final), run_id))
            harness.db.connection.commit()
            return {**final, "run_id": run_id}

    harness.supervisor.dispatcher.runner_factory = lambda worktree, wake: Runner()
    return resumed


def page(harness, question=BLOCKED["blocker"]["question"], kind="env_blocker"):
    return harness.db.record_escalation("HAN-86", "run-HAN-86", kind, question, 2)["id"]


@pytest.mark.parametrize("status", ["blocked", "waiting"])
def test_the_same_blocker_after_a_resume_pages_nobody_again(tmp_path, status):
    """With the real unblock ladder: the re-test that fails is quiet, because the question is already open.

    A result that carries a blocker is a block whatever its status says (Harbor's own router reads it so).
    """

    from harbor.unblock import UnblockLadder

    harness = Harness(tmp_path)
    ladder = UnblockLadder(harness.db, linear=harness.linear, notifier=harness.notices.notify)
    harness.supervisor.unblock_ladder = ladder
    ticket = {"identifier": "HAN-86", "id": "lin-86", "title": "Spacing strip", "state": "In Progress"}
    harness.db.connection.execute("DELETE FROM escalations")                    # let the real ladder file the page
    asyncio.run(ladder.handle(ticket, {"id": "run-HAN-86"}, BLOCKED))          # the original block and its page
    [escalation] = harness.db.open_escalations()
    comments, notices = len(harness.linear.comments), len(harness.notices.sent)
    assert (comments, notices) == (1, 1)

    del harness.supervisor.resume_session

    class Runner:
        async def resume(self, run_id, instruction):
            final = {**BLOCKED, "status": status}                                  # the same blocker, word for word
            harness.db.connection.execute("UPDATE runs SET finished_at = ?, status = ?, final_json = ? WHERE id = ?",
                                          (iso(0), status, json.dumps(final), run_id))
            harness.db.connection.commit()
            return {**final, "run_id": run_id}

    harness.supervisor.dispatcher.runner_factory = lambda worktree, wake: Runner()
    harness.poll()
    harness.setup = NEW
    harness.poll()

    assert harness.rows() == [("run-HAN-86", "the project configuration", "resumed: the builder is blocked again")]
    assert [row["id"] for row in harness.db.escalations("HAN-86")] == [escalation["id"]]   # no second row
    assert [row["id"] for row in harness.db.open_escalations()] == [escalation["id"]]
    # One more comment (why the builder resumed) and one more notice (how it went); the ladder added neither.
    assert len(harness.linear.comments) == comments + 1
    assert harness.linear.comments[-1][1].startswith("[Harbor set-up change]")
    assert harness.notices.sent[notices:] == [
        "Harbor resumed HAN-86 after a set-up change (the project configuration changed); "
        "its builder is blocked again and waits for an answer."]
    harness.db.close()


def test_a_different_question_opened_during_the_resume_is_not_closed(tmp_path):
    harness = Harness(tmp_path)
    resumed = real_resume(harness, "waiting")
    original = harness.supervisor.dispatcher.runner_factory

    def factory(worktree, wake):
        runner = original(worktree, wake)
        turn = runner.resume

        async def resume(run_id, instruction):
            result = await turn(run_id, instruction)
            # The same turn raised a new page (a handoff gate, say), which supersedes the old one.
            page(harness, "The PR body is missing its proof section.", "handoff_gate")
            return result

        runner.resume = resume
        return runner

    harness.supervisor.dispatcher.runner_factory = factory
    harness.poll()
    harness.setup = NEW
    harness.poll()
    assert len(resumed) == 1
    assert [row["kind"] for row in harness.db.open_escalations()] == ["handoff_gate"]
    harness.db.close()


def test_a_run_that_blocked_after_this_process_started_already_ran_under_its_setup(tmp_path):
    first = Harness(tmp_path)
    first.poll()                                    # the old process recorded the old set-up
    restarted = Harness(tmp_path / "restart", db=first.db)
    restarted.setup = NEW
    # The new process started an hour ago; the run blocked half an hour ago, under the new set-up
    # (for example in the start-up replay of a known adapter), before the first poll could observe it.
    restarted.supervisor._setup_since = datetime.now(timezone.utc) - timedelta(hours=1)
    first.db.connection.execute("UPDATE runs SET finished_at = ?", (iso(30),))
    first.db.connection.commit()
    restarted.poll()
    assert restarted.resumed == [] and restarted.rows() == []
    first.db.close()


def test_a_live_workflow_edit_is_dated_when_harbor_sees_it(tmp_path):
    harness = Harness(tmp_path)
    harness.poll()
    harness.supervisor._setup_since = datetime.now(timezone.utc) - timedelta(hours=1)
    harness.db.connection.execute("UPDATE runs SET finished_at = ?", (iso(30),))   # blocked since the start
    harness.db.connection.commit()
    package = harness.supervisor.dispatcher.workflow.package
    (package / "workflow.toml").write_text((package / "workflow.toml").read_text() + "\n# edited while running\n")
    harness.setup = NEW                             # the edit changed the resolved configuration
    harness.poll()
    assert [run_id for run_id, _ in harness.resumed] == ["run-HAN-86"]
    harness.db.close()


def test_a_resume_cut_short_by_a_stop_is_recorded_as_interrupted(tmp_path):
    harness = Harness(tmp_path)
    harness.poll()
    harness.setup = NEW
    never = asyncio.Event()

    async def hang(run_id, prompt, *, before_launch=None):
        before_launch()
        await never.wait()

    harness.supervisor.resume_session = hang

    async def run():
        observation = PollResult(tuple(harness.db.tickets("Demo")), "snapshot", True, ())
        harness.supervisor.last_result = observation
        harness.supervisor.linear_healthy = True
        await harness.supervisor._resume_after_setup_change(observation)
        await asyncio.sleep(0.01)
        task = harness.supervisor._dispatch_tasks["HAN-86"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert harness.rows() == [("run-HAN-86", "the project configuration",
                               "interrupted: Harbor stopped before the builder finished")]
    assert "HAN-86" not in harness.supervisor._recovery_tickets
    harness.db.close()


def test_an_unreadable_setup_resumes_nothing_and_says_why(tmp_path):
    harness = Harness(tmp_path)

    def broken(workflow):
        raise ValueError("github_token_env must name an environment variable")

    harness.supervisor.setup_state = broken
    harness.poll()
    assert harness.resumed == []
    assert harness.supervisor.last_error == "set-up change resume: github_token_env must name an environment variable"
    harness.db.close()


def test_the_poll_cycle_runs_the_setup_step(tmp_path):
    harness = Harness(tmp_path)

    class ObservingPoller(Poller):
        async def poll(self):
            return PollResult(tuple(harness.db.tickets("Demo")), "snapshot", False, ())

    harness.supervisor.poller = ObservingPoller()

    async def cycle():
        await harness.supervisor.poll_once()
        await harness.supervisor._drain_recoveries()

    asyncio.run(cycle())                               # baseline
    harness.setup = NEW
    asyncio.run(cycle())
    assert [run_id for run_id, _ in harness.resumed] == ["run-HAN-86"]
    harness.db.close()


# --------------------------------------------------------------------------
# Doctor
# --------------------------------------------------------------------------

def test_doctor_reports_the_setting(tmp_path, monkeypatch):
    from test_builder_probe import Project, RecordingLinear, _doctor

    monkeypatch.setattr("harbor.cli.LinearClient", RecordingLinear)
    _, out = _doctor(Project(tmp_path / "off", monkeypatch), probe=False)
    assert "Resume on set-up change: off (set [recovery] resume_on_setup_change = true" in out, out
    _, out = _doctor(Project(tmp_path / "on", monkeypatch, workflow=ON), probe=False)
    assert "Resume on set-up change: on ([recovery] resume_on_setup_change = true)" in out, out

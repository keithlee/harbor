"""Resume a builder blocked on a set-up fault once Harbor's set-up has changed.

Opt-in: ``[recovery] resume_on_setup_change = true`` in workflow.toml (off when
absent). A builder that stops on an access, environment, proof-capability or
GitHub-transport blocker cannot continue until someone fixes the set-up, and
today it also needs an answer or a retry after the fix. With this on, Harbor
notices that the set-up it runs with is no longer the one the builder blocked
under (the project configuration or the installed Harbor changed) and resumes
that builder once, in its retained session, telling it to re-test the blocked
step. No model is asked whether to resume: the change itself is the trigger,
and the builder's own retry is the test.

It never answers a question; anything a human owns is left for a human, as before.
"""
from __future__ import annotations

import functools
import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from harbor.ticket_states import is_stopped

SETTING = "recovery.resume_on_setup_change"
# Blocker kinds that name a fault in the builder's set-up, not a choice.
SETUP_KINDS = frozenset({"env_blocker", "missing_proof_capability", "github_transport"})
QUESTION_PREVIEW = 300


def enabled(data: Mapping[str, Any] | None) -> bool:
    """Whether the workflow turns this on; False when absent."""

    from harbor.config.workflow import recovery_resume_on_setup_change
    return recovery_resume_on_setup_change(data)


@functools.lru_cache(maxsize=1)
def harbor_build() -> str:
    """A digest of the installed Harbor sources, so an upgrade is a set-up change.

    ``harbor.__version__`` does not move between releases, and a fix to Harbor
    itself is a common reason a blocked builder can continue. The digest is
    taken once per process: the running supervisor is the code it loaded.
    """

    root = Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        digest.update(str(path.relative_to(root)).encode())
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"unreadable")
    return digest.hexdigest()


@dataclass(frozen=True)
class Setup:
    """What a builder runs under: the resolved project configuration and the Harbor build."""

    config: str
    build: str

    def changed_from(self, other: "Setup") -> str:
        parts = []
        if self.config != other.config:
            parts.append("the project configuration")
        if self.build != other.build:
            parts.append("the installed Harbor")
        return " and ".join(parts)


def current(config: Any, workflow: Any) -> Setup:
    """The set-up of this process, from the same resolved settings the builder probe uses."""

    from harbor.probe import config_digest
    return Setup(config_digest(config, workflow), harbor_build())


@dataclass(frozen=True)
class Change:
    setup: Setup
    what: str      # "the project configuration", "the installed Harbor", or both
    at: datetime   # when Harbor first observed it


@dataclass(frozen=True)
class Case:
    """A blocked run to resume. Shaped like ``first_mate_recovery.Case`` where the supervisor reads it."""

    project: str
    ticket: str
    run_id: str
    session_id: str
    linear_id: str
    kind: str
    question: str
    status: str = "blocked"


def initialize(connection: sqlite3.Connection) -> None:
    # The set-up Harbor last observed for a project; changed_at is NULL until it first differs.
    connection.execute(
        "CREATE TABLE IF NOT EXISTS setup_state (project TEXT PRIMARY KEY, config TEXT NOT NULL, build TEXT NOT NULL, "
        "what TEXT NOT NULL DEFAULT '', changed_at TEXT)"
    )
    # One row per run: the set-up change it was last resumed for, and how that went.
    connection.execute(
        "CREATE TABLE IF NOT EXISTS setup_resumes (run_id TEXT PRIMARY KEY, ticket TEXT NOT NULL, config TEXT NOT NULL, "
        "build TEXT NOT NULL, what TEXT NOT NULL, outcome TEXT NOT NULL, at TEXT NOT NULL)"
    )


def _moment(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def observe(connection: sqlite3.Connection, project: str, setup: Setup, *, now: datetime | None = None) -> Change | None:
    """Record the set-up Harbor runs with now; return the latest change to it, if one was ever seen.

    The first observation is only a baseline: Harbor cannot know what the
    set-up was before it started recording, so nothing is resumed for it.
    """

    initialize(connection)
    now = now or datetime.now(timezone.utc)
    row = connection.execute(
        "SELECT config, build, what, changed_at FROM setup_state WHERE project = ?", (project,)
    ).fetchone()
    if row is None:
        with connection:
            connection.execute("INSERT INTO setup_state(project, config, build) VALUES (?, ?, ?)",
                               (project, setup.config, setup.build))
        return None
    previous = Setup(str(row[0]), str(row[1]))
    if previous != setup:
        what = setup.changed_from(previous)
        with connection:
            connection.execute(
                "UPDATE setup_state SET config = ?, build = ?, what = ?, changed_at = ? WHERE project = ?",
                (setup.config, setup.build, what, now.isoformat(timespec="seconds"), project),
            )
        return Change(setup, what, now)
    at = _moment(row[3])
    return Change(setup, str(row[2] or ""), at) if at is not None else None


def _final(raw: Any) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def setup_blocker(final: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The run's blocker when it is a set-up fault Harbor may re-test; ``None`` for anything a human owns."""

    from harbor.first_mate_recovery import _parked_for_human, needs_human
    from harbor.unblock import is_product_decision

    blocker = final.get("blocker")
    if not isinstance(blocker, Mapping):
        return None
    kind = "_".join(str(blocker.get("kind") or "").casefold().replace("-", "_").split())
    if kind not in SETUP_KINDS:
        return None
    if _parked_for_human(final) or needs_human(blocker) or is_product_decision(blocker):
        return None
    return blocker


def _resumed_for(connection: sqlite3.Connection, run_id: str) -> Setup | None:
    row = connection.execute("SELECT config, build FROM setup_resumes WHERE run_id = ?", (run_id,)).fetchone()
    return Setup(str(row[0]), str(row[1])) if row else None


def find_cases(connection: sqlite3.Connection, project: str, change: Change, *,
               stopped_states: Iterable[str] = ()) -> list[Case]:
    """Each ticket's latest run that blocked on a set-up fault before ``change`` and was not yet resumed for it."""

    initialize(connection)
    workflow_states = {"paused": tuple(stopped_states)}
    rows = connection.execute(
        """SELECT r.id, r.ticket, r.status, r.final_json, r.session_id, r.finished_at,
                  t.linear_id, t.hold, t.state_type, t.state
           FROM runs r JOIN tickets t ON t.identifier = r.ticket
           WHERE t.project = ? AND r.id = (SELECT r2.id FROM runs r2 WHERE r2.ticket = r.ticket
                 ORDER BY COALESCE(r2.finished_at, r2.started_at, r2.id) DESC, r2.id DESC LIMIT 1)""",
        (project,),
    ).fetchall()
    cases = []
    for run_id, ticket, status, final_json, session, finished, linear_id, hold, state_type, state in rows:
        if str(status or "").casefold() != "blocked" or not session:
            continue
        if hold or is_stopped(state, state_type, workflow_states):
            continue
        final = _final(final_json)
        blocker = setup_blocker(final)
        if blocker is None:
            continue
        from harbor.db import open_escalation_id
        from harbor.unblock import _question
        # The question as the ladder filed it (a blocker with none is filed under the run summary).
        question = _question(blocker) or str(final.get("summary") or "")
        if open_escalation_id(connection, str(ticket), question) is None:
            # Not parked on an open question: it was answered (the answer path owns the run, even
            # when its delivery failed), a Harbor fix is pending, or nothing was ever asked.
            continue
        blocked_at = _moment(finished)
        if blocked_at is None or blocked_at >= change.at:
            continue  # it blocked under the current set-up: nothing changed for it
        if _resumed_for(connection, str(run_id)) == change.setup:
            continue  # one resume per change, whether or not it worked
        from harbor.runner.quota import runner_identity
        if runner_identity(connection, str(run_id)) is None:
            # No recorded provider: nothing can rebuild this session, and a resume would be
            # delivered into a fresh one. This step only ever continues the retained session.
            continue
        cases.append(Case(project, str(ticket), str(run_id), str(session), str(linear_id or ""),
                          str(blocker.get("kind")), question))
    return cases


def claim(connection: sqlite3.Connection, case: Case, change: Change) -> bool:
    """Reserve this change's one resume for the run; False when it is already taken."""

    initialize(connection)
    if _resumed_for(connection, case.run_id) == change.setup:
        return False
    with connection:
        connection.execute(
            "INSERT INTO setup_resumes(run_id, ticket, config, build, what, outcome, at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET config = excluded.config, build = excluded.build, what = excluded.what, "
            "outcome = excluded.outcome, at = excluded.at",
            (case.run_id, case.ticket, change.setup.config, change.setup.build, change.what, "claimed",
             datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
    return True


def record_outcome(connection: sqlite3.Connection, run_id: str, outcome: str) -> None:
    with connection:
        connection.execute("UPDATE setup_resumes SET outcome = ? WHERE run_id = ?", (" ".join(outcome.split())[:500], run_id))


def _preview(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= QUESTION_PREVIEW else text[:QUESTION_PREVIEW - 1].rstrip() + "…"


def instruction(case: Case, change: Change) -> str:
    """What the resumed builder is told. It is given no answer, only the fact that the set-up changed."""

    return (
        f"Harbor's set-up changed since you reported your blocker on {case.ticket}: {change.what} changed. "
        "Nobody has answered your question, and nothing else is known about what the change fixed. "
        "Re-test only the step that was blocked. If it works now, continue the ticket from where you stopped. "
        "If it still fails, stop and report the same blocker again with the same kind and the same question, "
        "word for word; do not work around it and do not ask a different question for the same fault."
    )


def comment(case: Case, change: Change) -> str:
    return (
        f"[Harbor set-up change] Resuming the builder for {case.ticket}.\n"
        f"It was blocked on a set-up fault ({case.kind}): {_preview(case.question) or 'no question recorded'}\n"
        f"Since then {change.what} changed (seen {change.at.astimezone(timezone.utc):%Y-%m-%d %H:%M:%S} UTC), so "
        "Harbor asked the builder to re-test the blocked step in its retained session. Nobody answered the "
        "question. If the fault is still there the builder reports the same blocker "
        f"again and this ticket waits as before ({SETTING} = true)."
    )


__all__ = [
    "Case", "Change", "SETTING", "SETUP_KINDS", "Setup", "claim", "comment", "current", "enabled", "find_cases",
    "harbor_build", "initialize", "instruction", "observe", "record_outcome", "setup_blocker",
]

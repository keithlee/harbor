"""Capability faults: a runner permission denial is a project config fault, not a decision.

When the builder's runner refuses a tool call, the builder often ends
``blocked`` and phrases the refusal as a question. Answering it from the
ticket (First Mate) or paging the owner once per ticket treats a project-wide
configuration fault as a product decision. With ``[builder] capability_faults
= true`` Harbor instead parks the run without triage, posts one operator
notice per distinct denial for the project naming the config key that would
allow it, pauses dispatch for the project until the config digest changes,
then re-runs the builder probe (``harbor.probe``) and, when it passes, resumes
the parked runs in their existing sessions.

A turn is a capability fault only when all of these hold; anything else goes
to normal triage, so an unclear case escalates rather than going quiet:

* it ended ``blocked``, and its blocker is not a product question
  (``product_decision``, ``ambiguous_ac``, ``conflicting_instruction``);
* the runner reported the denials the turn *ended on* (see
  :func:`harbor.runner.stream.stopping_denials`): a denial the builder worked
  past is incidental;
* for every one of those denials a Harbor setting really allows it. The
  runner derives this from its own launch settings (:func:`launch_settings`
  of the argv it would build with the setting changed; see
  ``ClaudeRunner.capability_fixes``), not from a table here.

Harbor never edits the config: allowing the denial is the operator's call.
Only a minimal description is stored and shown: the tool and the command's
executable, never its arguments, environment assignments or input.

State lives in the ledger's existing ``events`` table (no migration):
``capability_fault.parked`` per parked run, ``capability_fault.probe`` per
probe of a changed config, and ``capability_fault.cleared`` once a probe
passed. The rows carry no ticket identifier column value, so they never read
as builder progress to the watchdog.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

PARKED = "capability_fault.parked"
PROBE = "capability_fault.probe"
CLEARED = "capability_fault.cleared"
CONFIG_FILE = ".harbor/workflow/workflow.toml"
# Blocker kinds that are the builder's own question: never hidden behind a denial.
DECISION_KINDS = frozenset({"product_decision", "ambiguous_ac", "conflicting_instruction"})
ALLOW_KEY = "harbor_allowed_by"  # set by the runner on each stopping denial
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}")
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.S)


@dataclass(frozen=True)
class Denial:
    tool: str
    kind: str  # "command" (with its executable) or "tool"
    target: str
    config_key: str


@dataclass(frozen=True)
class Fault:
    denials: tuple[Denial, ...]

    @property
    def signature(self) -> str:
        """The same denial on several tickets has the same signature."""
        items = sorted({(d.kind, d.target, d.config_key) for d in self.denials})
        return hashlib.sha256(json.dumps(items).encode()).hexdigest()[:16]

    def as_dict(self) -> list[dict[str, str]]:
        return [{"tool": d.tool, "kind": d.kind, "target": d.target, "config_key": d.config_key} for d in self.denials]


def _safe_word(value: Any, fallback: str) -> str:
    text = str(value or "")
    if "://" in text or "@" in text:
        return fallback  # a URL, possibly with credentials: never shown
    text = text.rsplit("/", 1)[-1]
    return text if _WORD.fullmatch(text) else fallback


def executable(command: str) -> str:
    """The command's executable name only: no arguments, environment assignments or path."""
    try:
        words = shlex.split(command)
    except ValueError:
        words = command.split()
    word = next((item for item in words if not _ASSIGNMENT.fullmatch(item)), "")
    return _safe_word(word, "a shell command")


def denial(item: Mapping[str, Any], config_key: str = "") -> Denial:
    """A minimal, safe description of one runner denial (never its input values)."""
    tool = _safe_word(item.get("tool_name") or item.get("tool"), "a tool")
    data = item.get("tool_input") if isinstance(item.get("tool_input"), Mapping) else {}
    command = data.get("command")
    if isinstance(command, str) and command.strip():
        return Denial(tool, "command", executable(command), config_key)
    return Denial(tool, "tool", tool, config_key)


# ---------------------------------------------------------------------------
# What a setting would allow (computed from the runner's real launch argv)
# ---------------------------------------------------------------------------

def launch_settings(argv: Iterable[str]) -> dict[str, Any]:
    """The permission facts a Claude Code argv sets: mode, Bash sandbox, sandboxed-Bash auto-approval."""
    argv = [str(item) for item in argv]
    mode = argv[argv.index("--permission-mode") + 1] if "--permission-mode" in argv[:-1] else None
    try:
        settings = json.loads(argv[argv.index("--settings") + 1]) if "--settings" in argv[:-1] else {}
    except ValueError:
        settings = {}
    sandbox = settings.get("sandbox") if isinstance(settings, Mapping) else None
    sandbox = sandbox if isinstance(sandbox, Mapping) else {}
    return {
        "permission_mode": mode,
        "sandbox": sandbox.get("enabled") is True,
        "auto_allow_bash": sandbox.get("enabled") is True and sandbox.get("autoAllowBashIfSandboxed") is True,
    }


def allows(launch: Mapping[str, Any], item: Mapping[str, Any]) -> bool:
    """Whether a launch with these settings lets the denied tool call run without a permission check.

    Only one grant is modelled, and only because Harbor's own launch settings
    turn it on: ``autoAllowBashIfSandboxed`` approves every sandboxed Bash
    command. Nothing Harbor configures approves an Edit or Write outside the
    worktree, another tool, or a network host for a non-Bash tool.
    """
    return str(item.get("tool_name") or "") == "Bash" and bool(launch.get("auto_allow_bash"))


def allowing_key(item: Mapping[str, Any], current: Mapping[str, Any],
                 alternatives: Mapping[str, Mapping[str, Any]]) -> str | None:
    """The setting whose launch would allow this denial, or ``None`` (no Harbor setting can)."""
    if allows(current, item):
        return None  # allowed already, yet denied: no setting explains it
    return next((key for key, launch in alternatives.items() if allows(launch, item)), None)


def classify(result: Mapping[str, Any]) -> Fault | None:
    """A capability fault, or ``None`` for normal triage (see the module docstring)."""
    if str(result.get("status") or "").casefold() != "blocked":
        return None
    blocker = result.get("blocker")
    if isinstance(blocker, Mapping) and str(blocker.get("kind") or "") in DECISION_KINDS:
        return None
    raw = result.get("permission_denials")
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    items = [item for item in raw if isinstance(item, Mapping)]
    if len(items) != len(raw) or not all(item.get(ALLOW_KEY) for item in items):
        return None  # a denial no Harbor setting allows is not a config fault
    return Fault(tuple(denial(item, str(item[ALLOW_KEY])) for item in items))


def notice(project: str, ticket: str, fault: Fault) -> str:
    """One operator notice; the denied thing and its config key come first (notices are length-capped)."""
    first = fault.denials[0]
    more = len({(d.kind, d.target) for d in fault.denials}) - 1
    keys = ", ".join(dict.fromkeys(d.config_key for d in fault.denials))
    what = f"the {first.tool} command `{first.target}`" if first.kind == "command" else f"the {first.tool} tool"
    return (
        f"{project} paused: the builder's runner denied {what}"
        + (f" (+{more} more)" if more > 0 else "")
        + f". Setting {keys} in {CONFIG_FILE} would allow it. Harbor changed no config; a config change re-runs "
        f"the builder probe and resumes the parked runs (first: {ticket})."
    )


# ---------------------------------------------------------------------------
# Ledger state (the existing ``events`` table)
# ---------------------------------------------------------------------------

def _insert(connection: Any, project: str, event_type: str, payload: Mapping[str, Any]) -> None:
    with connection:
        connection.execute(
            "INSERT INTO events(project, identifier, event_type, payload_json, snapshot_hash, at) "
            "VALUES (?, NULL, ?, ?, NULL, ?)",
            (project, event_type, json.dumps(dict(payload), sort_keys=True),
             datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )


def _rows(connection: Any, project: str, event_types: Iterable[str]) -> list[tuple[int, str, dict[str, Any]]]:
    names = tuple(event_types)
    rows = connection.execute(
        f"SELECT id, event_type, payload_json FROM events WHERE project = ? AND event_type IN "
        f"({', '.join('?' for _ in names)}) ORDER BY id", (project, *names),
    ).fetchall()
    result = []
    for row in rows:
        try:
            payload = json.loads(row[2])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            result.append((int(row[0]), str(row[1]), payload))
    return result


def open_parks(connection: Any, project: str) -> list[dict[str, Any]]:
    """The latest park per ticket since the last cleared probe, oldest first."""
    parks: dict[str, dict[str, Any]] = {}
    for _, kind, payload in _rows(connection, project, (PARKED, CLEARED)):
        if kind == CLEARED:
            parks.clear()
        elif payload.get("ticket"):
            parks.pop(str(payload["ticket"]), None)
            parks[str(payload["ticket"])] = payload
    return list(parks.values())


def record_park(connection: Any, project: str, *, ticket: str, run_id: str, fault: Fault, digest: str) -> bool:
    """Record a parked run. True when no open park already has this denial (so the notice is new)."""
    seen = any(item.get("signature") == fault.signature for item in open_parks(connection, project))
    _insert(connection, project, PARKED, {
        "ticket": ticket, "run_id": run_id, "signature": fault.signature, "denials": fault.as_dict(),
        "config_digest": digest,
    })
    return not seen


def restore_park(connection: Any, project: str, park: Mapping[str, Any]) -> None:
    """Re-park a run whose resume was refused (Harbor stopped or paused after the probe passed)."""
    _insert(connection, project, PARKED, dict(park))


def probed(connection: Any, project: str, digest: str) -> bool:
    """Whether the probe already ran for this config digest since the last clear."""
    for _, kind, payload in reversed(_rows(connection, project, (PROBE, CLEARED))):
        if kind == CLEARED:
            return False
        if payload.get("config_digest") == digest:
            return True
    return False


def record_probe(connection: Any, project: str, digest: str, passed: bool) -> None:
    _insert(connection, project, PROBE, {"config_digest": digest, "passed": bool(passed)})
    if passed:
        _insert(connection, project, CLEARED, {"config_digest": digest})


__all__ = [
    "ALLOW_KEY", "CLEARED", "Denial", "Fault", "PARKED", "PROBE", "allowing_key", "allows", "classify", "denial",
    "executable", "launch_settings", "notice", "open_parks", "probed", "record_park", "record_probe", "restore_park",
]

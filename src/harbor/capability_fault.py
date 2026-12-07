"""Capability faults: a runner permission denial is a project config fault, not a decision.

When the builder's runner refuses a command, path or host, the builder often
ends ``blocked`` and phrases the refusal as a question. Answering it from the
ticket (First Mate) or paging the owner once per ticket treats a project-wide
configuration fault as a product decision. With ``[builder] capability_faults
= true`` Harbor instead:

* classifies the blocked turn from the runner's own structured
  ``permission_denials`` (never from the builder's prose),
* parks the run without triage and posts one operator notice per distinct
  denial for the project, naming the denied thing and the config key that
  would allow it,
* pauses dispatch for the project until the config digest changes, then
  re-runs the builder probe (``harbor.probe``) and, when it passes, resumes
  the parked runs in their existing sessions.

Harbor never edits the config: allowing the denial is the operator's call.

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
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit

from harbor.url_credentials import redact_userinfo

PARKED = "capability_fault.parked"
PROBE = "capability_fault.probe"
CLEARED = "capability_fault.cleared"
CONFIG_FILE = ".harbor/workflow/workflow.toml"
_MAX_TARGET = 100
_SECRET = re.compile(r"(?i)\b(token|secret|password|passwd|api[_-]?key|authorization)(\s*[=:]\s*|\s+)(bearer\s+)?\S+")
_TMP = (PurePosixPath("/tmp"), PurePosixPath("/private/tmp"))


@dataclass(frozen=True)
class Denial:
    tool: str
    kind: str  # command, path, host or tool
    target: str
    config_key: str

    def describe(self) -> str:
        return f"{self.kind} `{self.target}` ({self.tool}); the key that would allow it: {self.config_key}"


@dataclass(frozen=True)
class Fault:
    denials: tuple[Denial, ...]

    @property
    def signature(self) -> str:
        """The same denial on several tickets has the same signature."""
        items = sorted({(d.kind, d.target, d.config_key) for d in self.denials})
        return hashlib.sha256(json.dumps(items).encode()).hexdigest()[:16]

    def describe(self) -> str:
        return "; ".join(dict.fromkeys(d.describe() for d in self.denials))

    def as_dict(self) -> list[dict[str, str]]:
        return [{"tool": d.tool, "kind": d.kind, "target": d.target, "config_key": d.config_key} for d in self.denials]


def _clean(text: Any) -> str:
    """One line, credentials redacted, bounded: the denial is shown to the operator."""
    value = " ".join(redact_userinfo(str(text or "")).split())
    value = _SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", value)
    return value if len(value) <= _MAX_TARGET else value[: _MAX_TARGET - 1] + "…"


def _under_tmp(path: str) -> bool:
    candidate = PurePosixPath(path)
    return any(candidate == root or root in candidate.parents for root in _TMP)


def denial(item: Mapping[str, Any]) -> Denial:
    """Map one runner denial to what was denied and the config key that would allow it."""
    tool = _clean(item.get("tool_name") or item.get("tool") or "unknown tool")
    data = item.get("tool_input") if isinstance(item.get("tool_input"), Mapping) else {}
    url = data.get("url")
    if isinstance(url, str) and url.strip():
        host = urlsplit(url.strip()).hostname or url
        return Denial(tool, "host", _clean(host), "[builder] allowed_domains")
    path = next((data[key] for key in ("file_path", "notebook_path", "path") if isinstance(data.get(key), str)), None)
    if path:
        key = "[builder] allow_tmp" if _under_tmp(path) else "[builder] permission_mode"
        return Denial(tool, "path", _clean(path), key)
    command = data.get("command")
    if isinstance(command, str) and command.strip():
        return Denial(tool, "command", _clean(command), "[builder] permission_mode")
    return Denial(tool, "tool", tool, "[builder] permission_mode")


def classify(result: Mapping[str, Any]) -> Fault | None:
    """A blocked turn with runner-reported denials, or ``None``.

    Only the runner's ``permission_denials`` metadata counts. A builder that
    merely says it lacked permission has none, and goes to normal triage.
    """
    if str(result.get("status") or "").casefold() != "blocked":
        return None
    raw = result.get("permission_denials")
    if not isinstance(raw, (list, tuple)):
        return None
    denials = tuple(denial(item) for item in raw if isinstance(item, Mapping))
    return Fault(denials) if denials else None


def notice(project: str, ticket: str, fault: Fault) -> str:
    """One operator notice; the denied thing and its config key come first (notices are length-capped)."""
    first = fault.denials[0]
    more = len({(d.kind, d.target) for d in fault.denials}) - 1
    keys = ", ".join(dict.fromkeys(d.config_key for d in fault.denials))
    return (
        f"{project} paused: the builder's runner denied {first.kind} `{first.target}`"
        + (f" (+{more} more)" if more > 0 else "")
        + f". Allow it with {keys} in {CONFIG_FILE}. Harbor changed no config; a config change re-runs the "
        f"builder probe and resumes the parked runs (first: {ticket})."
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
    "CLEARED", "Denial", "Fault", "PARKED", "PROBE", "classify", "denial", "notice", "open_parks", "probed",
    "record_park", "record_probe",
]

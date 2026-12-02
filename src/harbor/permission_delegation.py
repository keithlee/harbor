"""Permission blockers: Harbor runs a builder's denied commands itself, before asking a person.

A sandboxed builder (Codex, or Claude with ``[builder] sandbox = true``)
cannot run some commands at all: ``adb`` and ``xcrun simctl`` cannot reach
their system services, and writes outside the worktree are denied. A Claude
builder's permission mode (``dontAsk``, or the ``auto`` classifier) can also
refuse a command. The builder reports such a command as a
``permission_blocker`` with the exact ``commands`` and ``cwd`` it needed. When
the project opts in (``[decisions] delegate_permissions = true``), the unblock
ladder checks them against :mod:`harbor.operator_guard`'s allowlist and
:class:`harbor.permission_executor.CommandExecutor` runs them, with no model
and no shell, instead of paging a person.

This module holds what that needs besides the execution itself: which
blockers qualify, the ledger receipts (one per delegated command list, with
redacted commands and output), redaction of credential values and their
encoded spellings, and the text handed back to the resumed builder. Repeats,
the per-ticket cap and any refusal fall through to the ordinary human
escalation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from harbor.operator_guard import MAX_COMMAND_CHARS

# A ticket that keeps needing delegated runs has a problem a person should see.
MAX_DELEGATIONS_PER_TICKET = 3
# Per stream, per command, in receipts and in the text handed back to the builder.
MAX_OUTPUT_CHARS = 4_000

# An env_blocker is delegated only when its own words say a permission or
# sandbox denial stopped it, and it names the commands.
DENIAL_MARKERS = (
    "operation not permitted",
    "permission denied",
    "permission was denied",
    "not permitted",
    "denied by",
    "was denied",
    "sandbox",
    "dontask",
    "don't-ask",
    "don't ask",
)
_SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|ACCESS_KEY|PRIVATE_KEY|CREDENTIAL|"
                          r"SESSION_KEY|_DSN$|DATABASE_URL")
_URL_USERINFO = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s@]+@", re.IGNORECASE)
_ALWAYS_SECRET = ("GITHUB_TOKEN", "GH_TOKEN", "GH_ENTERPRISE_TOKEN", "LINEAR_API_KEY", "HARBOR_LINEAR_API_KEY",
                  "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def blocker_commands(blocker: Mapping[str, Any]) -> tuple[str, ...]:
    """The exact shell commands a blocker asks Harbor to run, in order."""

    value = blocker.get("commands")
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())


def _kind(blocker: Mapping[str, Any]) -> str:
    return _text(blocker.get("kind")).strip().casefold().replace("-", "_")


def is_delegable(blocker: Mapping[str, Any]) -> bool:
    """Whether this blocker is a permission/sandbox denial with commands to run."""

    if not blocker_commands(blocker):
        return False
    kind = _kind(blocker)
    if kind == "permission_blocker":
        return True
    if kind != "env_blocker":
        return False
    text = " ".join(_text(blocker.get(key)) for key in ("question", "evidence")).casefold()
    return any(marker in text for marker in DENIAL_MARKERS)


def secret_values(env: Mapping[str, str], names: Iterable[str] = ()) -> tuple[str, ...]:
    """Credential values present in ``env``: the well-known token variables, the configured ones, and *_TOKEN etc."""

    wanted = {*_ALWAYS_SECRET, *(name for name in names if name)}
    values = {
        value.strip() for name, value in env.items()
        if (name in wanted or _SECRET_NAME.search(name.upper()) or _URL_USERINFO.search(value))
        and len(value.strip()) >= 8
    }
    # Longest first, so a value that contains another is replaced whole.
    return tuple(sorted(values, key=len, reverse=True))


def _encoded_forms(secret: str) -> set[str]:
    """Spellings of ``secret`` a command could print: reversed, hex, and base64 at any byte alignment.

    Base64 of a longer stream that contains the secret shifts with the bytes in
    front of it, so for each of the three alignments only the characters that
    depend on the secret's bytes alone are kept; that stable middle appears in
    any encoding of a stream holding the secret at that alignment.
    """

    import base64

    raw = secret.encode("utf-8")
    forms = {secret[::-1], raw.hex(), raw.hex().upper()}
    for offset in range(3):
        encoded = base64.b64encode(b"\0" * offset + raw).decode("ascii")
        start = -(-8 * offset // 6)  # the first character made only of the secret's bits
        end = (8 * (offset + len(raw))) // 6  # past the last such character
        core = encoded[start:end]
        forms.update({core, core.translate(str.maketrans("+/", "-_"))})
    return {form for form in forms if len(form) >= 8}


def redact(text: str, secrets: Sequence[str]) -> str:
    """Replace every credential value, and its reversed, hex and base64 spellings, with ``[redacted]``."""

    forms = set(secrets)
    for value in secrets:
        if len(value) >= 8:
            forms |= _encoded_forms(value)
    for value in sorted(forms, key=len, reverse=True):
        if value:
            text = text.replace(value, "[redacted]")
    return text


def truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    text = _text(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {len(text) - limit} more characters truncated by Harbor]"


def request_digest(commands: Sequence[str], cwd: Path) -> str:
    payload = json.dumps({"cwd": str(cwd), "commands": list(commands)}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def receipts_schema(connection: Any) -> None:
    """Operational receipts only: what ran, where, and how it ended (outputs truncated and redacted)."""

    connection.execute("""CREATE TABLE IF NOT EXISTS permission_delegations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticket TEXT NOT NULL,
        run_id TEXT,
        digest TEXT NOT NULL,
        final_digest TEXT,
        cwd TEXT NOT NULL,
        commands_json TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT,
        results_json TEXT,
        model TEXT,
        resumed INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        finished_at TEXT,
        UNIQUE(ticket, digest))""")
    connection.commit()


def final_digest(final: Mapping[str, Any]) -> str:
    """Identifies one blocked result, so a replay of it is told apart from the builder blocking again."""

    try:
        payload = json.dumps(final, sort_keys=True, default=str)
    except (TypeError, ValueError):
        payload = repr(final)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class Claim:
    receipt_id: int | None
    refusal: str | None = None
    # Set when this exact blocked result was already delegated and the builder resumed.
    replay_of: int | None = None


def claim(connection: Any, ticket: str, run_id: str, digest: str, cwd: Path, commands: Sequence[str],
          *, cap: int = MAX_DELEGATIONS_PER_TICKET, final: str = "") -> Claim:
    """Reserve one delegation, or say why not (duplicate content or per-ticket cap)."""

    receipts_schema(connection)
    with connection:
        existing = connection.execute(
            "SELECT id, status, final_digest, resumed FROM permission_delegations WHERE ticket=? AND digest=?",
            (ticket, digest),
        ).fetchone()
        if existing is not None:
            if final and existing[2] == final and existing[1] == "ran" and existing[3]:
                return Claim(None, replay_of=int(existing[0]))
            return Claim(None, f"Harbor already handled these exact commands for {ticket} "
                               f"(receipt #{existing[0]}, {existing[1]}); Harbor does not run them twice")
        count = connection.execute(
            "SELECT COUNT(*) FROM permission_delegations WHERE ticket=?", (ticket,),
        ).fetchone()[0]
        if count >= cap:
            return Claim(None, f"the per-ticket cap of {cap} delegated command runs is reached")
        cursor = connection.execute(
            "INSERT OR IGNORE INTO permission_delegations(ticket, run_id, digest, final_digest, cwd, commands_json,"
            " status, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (ticket, run_id or None, digest, final or None, str(cwd), json.dumps(list(commands)), "running", _now()),
        )
        if cursor.rowcount != 1:
            return Claim(None, "another Harbor process claimed these commands first")
        return Claim(int(cursor.lastrowid))


def finish(connection: Any, receipt_id: int, outcome: "OperatorOutcome") -> None:
    with connection:
        connection.execute(
            "UPDATE permission_delegations SET status=?, reason=?, results_json=?, model=?, finished_at=? WHERE id=?",
            (outcome.status, outcome.reason, json.dumps([dict(item) for item in outcome.results]),
             outcome.model, _now(), receipt_id),
        )


def mark_resumed(connection: Any, receipt_id: int) -> None:
    with connection:
        connection.execute("UPDATE permission_delegations SET resumed=1 WHERE id=?", (receipt_id,))


@dataclass(frozen=True)
class OperatorOutcome:
    status: str  # "ran" | "refused" | "failed"
    reason: str = ""
    results: tuple[Mapping[str, Any], ...] = ()
    model: str = ""

    @property
    def ran(self) -> bool:
        return self.status == "ran"


def results_text(outcome: OperatorOutcome) -> str:
    """The results as the builder reads them in its resumed session."""

    parts = []
    for item in outcome.results:
        parts.append(
            f"$ {item['command']}\nexit code: {item['exit_code']}\n"
            f"stdout:\n{item['stdout'] or '(empty)'}\nstderr:\n{item['stderr'] or '(empty)'}"
        )
    return "\n\n".join(parts)


def operator_for(
    *,
    enabled: bool,
    env: Mapping[str, str] | None = None,
    secret_names: Iterable[str] = (),
    repo: Any = None,
    base_branch: str = "main",
) -> tuple[Any, str]:
    """The project's command executor, or None, with a one-line explanation either way.

    No model is involved, so any project can turn it on; it only needs the
    operator's checkout for git commands and Harbor's configured repository
    URL for a fetch or push (see harbor.permission_executor).
    """

    if not enabled:
        return None, "off (set [decisions] delegate_permissions = true to let Harbor run permission-blocked commands)"
    from harbor.permission_executor import CommandExecutor
    executor = CommandExecutor(env=dict(env or {}), secret_names=tuple(name for name in secret_names if name),
                               repo=Path(repo) if repo else None, base_branch=base_branch)
    return executor, ("on: Harbor runs allowlisted permission-blocked commands itself (no model, no shell), "
                      "outside the builder sandbox")


def github_operator_env(child_env: Mapping[str, str], environ: Mapping[str, str]) -> dict[str, str]:
    """The builder's GitHub settings, plus the project's token under the variable it names.

    Like every GitHub-facing part of Harbor (harbor.github_token), the executor
    uses one token per project: the variable ``HARBOR_GITHUB_TOKEN_ENV``
    names. It only ever reaches git's fetch or push, as a header passed by
    environment; no delegated command gets it. Nothing is copied to the GitHub
    CLI's own variables, because Harbor never runs it.
    """

    env = {str(k): str(v) for k, v in child_env.items()}
    name = env.get("HARBOR_GITHUB_TOKEN_ENV", "")
    token = environ.get(name, "") if name else ""
    if token:
        env[name] = token
    return env


__all__ = [
    "MAX_DELEGATIONS_PER_TICKET",
    "OperatorOutcome",
    "blocker_commands",
    "claim",
    "finish",
    "github_operator_env",
    "is_delegable",
    "operator_for",
    "receipts_schema",
    "redact",
    "request_digest",
    "final_digest",
    "mark_resumed",
    "results_text",
    "secret_values",
]

"""Permission blockers: which blockers Harbor may run itself, their ledger receipts, and redaction.

The commands are checked by :mod:`harbor.operator_guard` and run by
:class:`harbor.permission_executor.CommandExecutor`, with no model and no
shell. Repeats, the per-ticket cap and any refusal go to a person.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_DELEGATIONS_PER_TICKET = 3  # a ticket that keeps needing them has a problem a person should see
MAX_OUTPUT_CHARS = 4_000  # per stream, per command, in receipts and in the resume text

# An env_blocker is delegated only when its own words report a permission or sandbox denial.
DENIAL_MARKERS = ("operation not permitted", "permission denied", "permission was denied", "not permitted",
                  "denied by", "was denied", "sandbox", "dontask", "don't-ask", "don't ask")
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
    value = [value] if isinstance(value, str) else value if isinstance(value, (list, tuple)) else []
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())


def _kind(blocker: Mapping[str, Any]) -> str:
    return _text(blocker.get("kind")).strip().casefold().replace("-", "_")


def is_delegable(blocker: Mapping[str, Any]) -> bool:
    """Whether this blocker is a permission/sandbox denial with commands to run."""

    kind = _kind(blocker)
    text = " ".join(_text(blocker.get(key)) for key in ("question", "evidence")).casefold()
    return bool(blocker_commands(blocker)) and (kind == "permission_blocker" or (
        kind == "env_blocker" and any(marker in text for marker in DENIAL_MARKERS)))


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
    """Reversed, hex, and base64 at each byte alignment (only the characters that depend on the secret alone)."""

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
    return text if len(text) <= limit else text[:limit] + f"\n[... {len(text) - limit} more characters truncated]"


def request_digest(commands: Sequence[str], cwd: Path) -> str:
    payload = json.dumps({"cwd": str(cwd), "commands": list(commands)}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def receipts_schema(connection: Any) -> None:
    """Operational receipts only: what ran, where, and how it ended (outputs truncated and redacted)."""

    connection.execute("""CREATE TABLE IF NOT EXISTS permission_delegations (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ticket TEXT NOT NULL, run_id TEXT, digest TEXT NOT NULL,
        final_digest TEXT, cwd TEXT NOT NULL, commands_json TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
        results_json TEXT, model TEXT, resumed INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,
        finished_at TEXT, UNIQUE(ticket, digest))""")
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
    replay_of: int | None = None  # this exact blocked result was already delegated and resumed


def claim(connection: Any, ticket: str, run_id: str, digest: str, cwd: Path, commands: Sequence[str],
          *, cap: int = MAX_DELEGATIONS_PER_TICKET, final: str = "") -> Claim:
    """Reserve one delegation, or say why not (duplicate content or per-ticket cap)."""

    receipts_schema(connection)
    with connection:
        existing = connection.execute("SELECT id, status, final_digest, resumed FROM permission_delegations "
                                      "WHERE ticket=? AND digest=?", (ticket, digest)).fetchone()
        if existing is not None:
            if final and existing[2] == final and existing[1] == "ran" and existing[3]:
                return Claim(None, replay_of=int(existing[0]))
            return Claim(None, f"Harbor already handled these exact commands for {ticket} "
                               f"(receipt #{existing[0]}, {existing[1]}); Harbor does not run them twice")
        if connection.execute("SELECT COUNT(*) FROM permission_delegations WHERE ticket=?", (ticket,)).fetchone()[0] >= cap:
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

    return "\n\n".join(f"$ {item['command']}\nexit code: {item['exit_code']}\nstdout:\n{item['stdout'] or '(empty)'}"
                       f"\nstderr:\n{item['stderr'] or '(empty)'}" for item in outcome.results)


def operator_for(*, enabled: bool, env: Mapping[str, str] | None = None, secret_names: Iterable[str] = (),
                 repo: Any = None, base_branch: str = "main") -> tuple[Any, str]:
    """The project's command executor (no model is involved), or None, with a one-line explanation."""

    if not enabled:
        return None, "off (set [decisions] delegate_permissions = true to let Harbor run permission-blocked commands)"
    from harbor.permission_executor import CommandExecutor
    executor = CommandExecutor(env=dict(env or {}), secret_names=tuple(name for name in secret_names if name),
                               repo=Path(repo) if repo else None, base_branch=base_branch)
    return executor, ("on: Harbor runs allowlisted permission-blocked commands itself (no model, no shell), "
                      "outside the builder sandbox")


def github_operator_env(child_env: Mapping[str, str], environ: Mapping[str, str]) -> dict[str, str]:
    """The builder's GitHub settings plus the project's token (one per project, #50), for git's fetch and push only."""

    env = {str(k): str(v) for k, v in child_env.items()}
    if (name := env.get("HARBOR_GITHUB_TOKEN_ENV", "")) and environ.get(name):
        env[name] = environ[name]
    return env


__all__ = ["MAX_DELEGATIONS_PER_TICKET", "OperatorOutcome", "blocker_commands", "claim", "final_digest", "finish",
           "github_operator_env", "is_delegable", "mark_resumed", "operator_for", "receipts_schema", "redact",
           "request_digest", "results_text", "secret_values"]

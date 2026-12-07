"""The Linear comment Harbor posts when a builder needs a person's answer.

The comment carries only what a person needs to answer: the question, the
options, the recommendation, one line of evidence and how to reply.  What
Harbor searched, why it could not answer itself and how often it tried stay in
the ``escalations`` ledger; the console's ``/why <escalation-id>`` prints them.

Harbor remembers which Linear comment it posted for which escalation
(``escalation_comments``).  When the builder rewords a question that is still
open, Harbor edits that comment in place instead of posting a near-duplicate.
If the edit fails it posts a new comment, so the question is never lost.
"""

from __future__ import annotations

import hashlib
import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from typing import Any

MARKER_PREFIX = "harbor:escalation:"
# Evidence is one short line; the full text stays with the builder's result.
EVIDENCE_LIMIT = 160


def marker(escalation_id: Any) -> str:
    """The hidden marker tying a comment to its escalation row."""

    return f"<!-- {MARKER_PREFIX}{escalation_id} -->"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _one_line(value: Any, limit: int) -> str:
    if isinstance(value, (list, tuple)):
        value = next((item for item in value if _text(item).strip()), "")
    line = next((part for part in _text(value).splitlines() if part.strip()), "")
    line = " ".join(line.split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _options(blocker: Mapping[str, Any]) -> list[str]:
    value = blocker.get("options")
    if not isinstance(value, (list, tuple)):
        return []
    return [" ".join(_text(item).split()) for item in value if _text(item).strip()]


def render(
    ticket_id: str,
    escalation_id: Any,
    blocker: Mapping[str, Any],
    *,
    question: str,
    reply: str,
    note: str = "",
) -> str:
    """The readable escalation comment.

    ``reply`` says how to answer; ``note`` is an optional short line shown
    under the recommendation (for example why Harbor did not apply it).
    """

    label = f" (escalation #{escalation_id})" if escalation_id is not None else ""
    lines = [f"**{ticket_id} is blocked and needs your answer{label}.**", "", f"**Question:** {question.strip()}"]
    options = _options(blocker)
    if options:
        lines += ["", "**Options:**", *(f"{number}. {option}" for number, option in enumerate(options, start=1))]
    recommendation = " ".join(_text(blocker.get("recommendation")).split())
    index = blocker.get("recommended_option_index")
    picked = (
        index + 1 if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(options) else None
    )
    if picked is not None or recommendation:
        if picked is not None:
            text = f"option {picked}: {recommendation or options[picked - 1]}"
        else:
            text = recommendation
        lines += ["", f"**Recommended:** {text}"]
    if note.strip():
        lines.append(" ".join(note.split()))
    evidence = _one_line(blocker.get("evidence"), EVIDENCE_LIMIT)
    if evidence:
        lines += ["", f"**Evidence:** {evidence}"]
    lines += ["", f"**To answer:** {reply.strip()}"]
    if escalation_id is not None:
        lines.append(marker(escalation_id))
    return "\n".join(lines)


# --- which comment belongs to which escalation -----------------------------------------------


def _connection(db: Any) -> Any:
    connection = getattr(db, "connection", None) if db is not None else None
    return connection if connection is not None and hasattr(connection, "execute") else None


def _ensure(connection: Any) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS escalation_comments ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, issue_id TEXT NOT NULL, ticket TEXT, "
        "escalation_id INTEGER NOT NULL, comment_id TEXT NOT NULL, created_at TEXT NOT NULL, "
        "body_hash TEXT, note TEXT)"
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(escalation_comments)")}
    for column in ("body_hash", "note"):
        if column not in columns:
            connection.execute(f"ALTER TABLE escalation_comments ADD COLUMN {column} TEXT")


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def remember(
    db: Any, issue_id: str, ticket_id: str, escalation_id: Any, comment_id: str, *, body: str = "", note: str = "",
) -> None:
    """Record that ``comment_id`` now shows ``body`` for ``escalation_id``."""

    connection = _connection(db)
    if connection is None or not comment_id or not re.fullmatch(r"\d+", str(escalation_id)):
        return
    _ensure(connection)
    with connection:
        connection.execute(
            "INSERT INTO escalation_comments(issue_id, ticket, escalation_id, comment_id, created_at, body_hash, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (str(issue_id), str(ticket_id), int(escalation_id), str(comment_id),
             datetime.now(timezone.utc).isoformat(timespec="seconds"), _digest(body) if body else None, note),
        )


def last_posted(db: Any, issue_id: str, escalation_id: Any) -> dict[str, str] | None:
    """What Harbor last showed for this escalation on this issue, or ``None``.

    ``body_hash`` is the digest of that comment body and ``note`` the line
    shown under its recommendation, so a re-ask can be rendered the same way.
    """

    connection = _connection(db)
    if connection is None or not re.fullmatch(r"\d+", str(escalation_id)):
        return None
    _ensure(connection)
    row = connection.execute(
        "SELECT comment_id, body_hash, note FROM escalation_comments WHERE issue_id = ? AND escalation_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (str(issue_id), int(escalation_id)),
    ).fetchone()
    if row is None:
        return None
    return {"comment_id": str(row[0]), "body_hash": str(row[1] or ""), "note": str(row[2] or "")}


def unchanged(db: Any, issue_id: str, escalation_id: Any, body: str) -> bool:
    """Whether ``body`` is exactly what Harbor last showed for this escalation."""

    shown = last_posted(db, issue_id, escalation_id)
    return shown is not None and shown["body_hash"] == _digest(body)


def editable_comment(db: Any, issue_id: str, ticket_id: str, escalation_id: Any) -> str | None:
    """The Harbor comment to edit for this escalation, or ``None`` to post a new one.

    Harbor edits its newest escalation comment on the issue only when that
    comment shows this same escalation, or the escalation recorded just
    before this one and replaced by it while still unanswered (the builder
    reworded or refined its open question).  An answered, resolved or older
    question gets a new comment.
    """

    connection = _connection(db)
    lister = getattr(db, "escalations", None) if db is not None else None
    if connection is None or escalation_id is None or not callable(lister):
        return None
    _ensure(connection)
    row = connection.execute(
        "SELECT comment_id, escalation_id FROM escalation_comments WHERE issue_id = ? ORDER BY id DESC LIMIT 1",
        (str(issue_id),),
    ).fetchone()
    if row is None:
        return None
    try:
        comment_id, shown, current = str(row[0]), int(row[1]), int(escalation_id)
    except (TypeError, ValueError):
        return None
    if shown == current:
        return comment_id
    earlier = [item for item in lister(ticket_id) if int(item.get("id") or 0) < current]
    if not earlier:
        return None
    previous = max(earlier, key=lambda item: int(item.get("id") or 0))
    if int(previous.get("id") or 0) == shown and previous.get("status") == "superseded":
        return comment_id
    return None


async def post(
    linear: Any,
    db: Any,
    issue_id: str,
    ticket_id: str,
    escalation_id: Any,
    body: str,
    create: Callable[[], Awaitable[tuple[bool, Any]]],
    comment_id_of: Callable[[Any], str | None],
    *,
    note: str = "",
) -> str:
    """Edit the escalation's existing comment, or post a new one.

    Returns ``"comment_edited"``, ``"comment"`` or ``""`` (nothing written).
    A failed edit (deleted comment, API error, ``success: false``) falls back
    to ``create``.
    """

    target = editable_comment(db, issue_id, ticket_id, escalation_id)
    update = getattr(linear, "update_comment", None) if linear is not None else None
    if target and callable(update):
        try:
            value = update(target, body)
            result = await value if inspect.isawaitable(value) else value
            edited = result is not None and not (isinstance(result, Mapping) and result.get("success") is False)
        except Exception:  # noqa: BLE001 - any failed edit falls back to a new comment
            edited = False
        if edited:
            remember(db, issue_id, ticket_id, escalation_id, target, body=body, note=note)
            record = getattr(db, "record_comment_receipt", None)
            if callable(record):
                # The comment id is already Harbor's; this keeps the new body's
                # duplicate guard too.
                record(issue_id, None, body)
            return "comment_edited"
    posted, result = await create()
    if not posted:
        return ""
    comment_id = comment_id_of(result)
    if comment_id:
        remember(db, issue_id, ticket_id, escalation_id, comment_id, body=body, note=note)
    return "comment"


# --- /why ------------------------------------------------------------------------------------


def explain(db: Any, escalation_id: str) -> str:
    """The ledger details behind one escalation, for the console's ``/why``."""

    lister = getattr(db, "escalations", None) if db is not None else None
    if not callable(lister):
        return "Harbor: /why unavailable · no escalation ledger is configured"
    wanted = str(escalation_id).strip().lstrip("#")
    if not re.fullmatch(r"\d+", wanted):
        return "Usage: /why <escalation-id> (ids are listed by /status)"
    rows = lister()
    row = next((item for item in rows if str(item.get("id")) == wanted), None)
    if row is None:
        return f"Harbor: no escalation #{wanted}"
    earlier = [
        item for item in rows
        if item.get("ticket") == row.get("ticket") and item.get("kind") == row.get("kind")
        and int(item.get("id") or 0) < int(wanted)
    ]
    deterministic = sum(1 for item in earlier if int(item.get("rung_resolved") or 0) == 0)
    first_mate = sum(1 for item in earlier if int(item.get("rung_resolved") or 0) == 1)
    searched = [str(item) for item in row.get("searched") or ()]
    lines = [
        f"Escalation #{wanted} · {row.get('ticket') or 'no ticket'} · {row.get('kind')} · "
        f"{row.get('status')} · opened {row.get('created_at')}",
        f"Question: {row.get('question')}",
        f"Reason: {row.get('reason') or 'none recorded'}",
        f"Prior attempts: {deterministic + first_mate} "
        f"(deterministic remediation {deterministic}, First Mate triage {first_mate})",
        f"Searched ({len(searched)}):" if searched else "Searched: none",
        *(f"  - {item}" for item in searched),
    ]
    if row.get("answer"):
        lines.append(f"Answer: {row.get('answer')}")
    if row.get("citation"):
        lines.append(f"Citation: {row.get('citation')}")
    return "\n".join(lines)


__all__ = [
    "EVIDENCE_LIMIT", "MARKER_PREFIX", "editable_comment", "explain", "last_posted", "marker", "post", "remember",
    "render", "unchanged",
]

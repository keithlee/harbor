"""``harbor escalations report``: what blocked builders asked, who settled it, and how long it waited.

Read-only. It is built from the ``escalations`` ledger table, which holds one
row per unblock-ladder result. The ledger keeps a row's current status, not
its history, so whether a row paged a human is read from what it still shows:

* the operator was notified about it, or it is still open for an operator;
* it is a rung-2 result or an answered row, unless the ladder auto-accepted it
  in the same call that recorded it (nobody is paged for that) and no operator
  answered it afterwards. First Mate's auto-accept comes later, of a question
  already parked for a human, so that row was a page;
* it is the ladder's operator-fix page (the project's GitHub token), which is
  recorded at rung 0 and recognised by how the ladder words its reason, so it
  still counts after it is closed or replaced, notified or not.

Any other row was settled by Harbor (a deterministic fix or a cited source).
The same question can have several rows, so the report groups rows into
distinct questions (one ticket, one normalised question text) and reports how
the latest ask of each ended.

The ``kind`` of a blocker is the one the builder reported. Harbor does not
verify it; the report says so.
"""
from __future__ import annotations

import sqlite3
import statistics
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from harbor.db import question_hash
from harbor.unblock import OPERATOR_FIX_NEXT_STEP

# The builder's blocker kinds (``schemas/run-result.json``), grouped by who can settle them.
DECISION_KINDS = frozenset({"product_decision", "ambiguous_ac", "design_decision", "new_product_decision", "product"})
SETUP_KINDS = frozenset({"env_blocker", "missing_proof_capability", "github_transport"})
CONFLICT_KINDS = frozenset({"conflicting_instruction"})
CATEGORIES: tuple[tuple[str, str], ...] = (
    ("decision", "a product or acceptance-criteria choice"),
    ("set-up", "access, environment, proof capability or GitHub transport"),
    ("conflict", "conflicting instructions"),
    ("other", "any other kind"),
)
# How a question ended, in the order the summary lists them.
OUTCOMES: tuple[tuple[str, str], ...] = (
    ("answered", "Answered by a human"),
    ("auto_accepted", "Auto-accepted first option"),
    ("settled_by_harbor", "Settled by Harbor (its own fix or a cited source)"),
    ("harbor_pending", "Harbor fix in progress"),
    ("superseded", "Replaced by a different question before any answer"),
    ("closed", "Closed without an answer"),
    ("waiting", "Waiting on a human now"),
)
QUESTION_PREVIEW = 200


def category(kind: Any) -> str:
    """``decision``, ``set-up``, ``conflict`` or ``other`` for a blocker kind."""

    name = "_".join(str(kind or "").casefold().replace("-", "_").split())
    if name in DECISION_KINDS:
        return "decision"
    if name in SETUP_KINDS:
        return "set-up"
    if name in CONFLICT_KINDS:
        return "conflict"
    return "other"


def _moment(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return max(0.0, (end - start).total_seconds())


def duration(seconds: float | None) -> str:
    """``2d 4h``, ``3h 20m``, ``12m`` or ``under a minute``; ``unknown`` without a value."""

    if seconds is None:
        return "unknown"
    minutes = int(seconds // 60)
    if minutes < 1:
        return "under a minute"
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _auto_accepted(connection: sqlite3.Connection, tables: set[str]) -> dict[int, bool]:
    """Escalations whose recorded answer is Harbor's auto-accept (not handed back as undelivered).

    The value says whether the ladder itself accepted it, in the call that
    recorded the row, so that nobody was paged for it.
    """

    if "auto_accepts" not in tables:
        return {}
    columns = {row[1] for row in connection.execute("PRAGMA table_info(auto_accepts)")}
    delivered = "COALESCE(delivered, 1) != 0" if "delivered" in columns else "1"
    found: dict[int, bool] = {}
    for escalation_id, source in connection.execute(f"SELECT escalation_id, source FROM auto_accepts WHERE {delivered}"):
        if escalation_id is not None:
            found[int(escalation_id)] = found.get(int(escalation_id), False) or str(source or "") == "ladder"
    return found


def _rows(connection: sqlite3.Connection, tables: set[str], project: str | None, since: str | None,
          auto_accepted: dict[int, bool]) -> list[dict]:
    columns = {row[1] for row in connection.execute("PRAGMA table_info(escalations)")}
    # A ledger from before the escalation-state migration has no status or answered_at.
    status = "status" if "status" in columns else "NULL"
    answered_at = "answered_at" if "answered_at" in columns else "NULL"
    notified = "notified" if "notified" in columns else "0"
    resolution = "resolution_id" if "resolution_id" in columns else "NULL"
    reason = "reason" if "reason" in columns else "NULL"
    where, args = [], []
    if project:
        if "tickets" not in tables:
            return []
        where.append("ticket IN (SELECT identifier FROM tickets WHERE lower(project) = lower(?))")
        args.append(project)
    if since:
        where.append("created_at >= ?")
        args.append(since)
    sql = (f"SELECT id, ticket, kind, question, rung_resolved, {status}, created_at, {answered_at}, {notified}, "
           f"{resolution}, {reason} FROM escalations"
           + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id")
    out = []
    for (row_id, ticket, kind, question, rung, row_status, created_at, row_answered_at, row_notified, resolution_id,
         row_reason) in connection.execute(sql, args):
        rung = int(rung or 0)
        # Same rule as the ledger: a legacy row with no status was a page (rung 2) or settled (rung 0/1).
        row_status = str(row_status or ("open" if rung >= 2 else "resolved")).casefold()
        # An operator answer always links a resolution; an auto-accept never does. An operator who
        # answers an auto-accepted escalation has overridden it: the answer on the row is theirs.
        auto = int(row_id) in auto_accepted and resolution_id is None
        unpaged = auto and auto_accepted[int(row_id)]
        operator_fix = rung < 2 and str(row_reason or "").endswith(OPERATOR_FIX_NEXT_STEP)
        out.append({
            "id": int(row_id), "ticket": str(ticket or ""), "kind": str(kind or ""), "question": str(question or ""),
            "status": row_status, "auto_accepted": auto,
            # See the module docstring. The ledger's own test for "waiting on an operator" is the open
            # status, whatever the rung.
            "paged": (bool(row_notified) or row_status == "open" or operator_fix
                      or (not unpaged and (rung >= 2 or row_status == "answered"))),
            "created_at": _moment(created_at), "answered_at": _moment(row_answered_at),
        })
    return out


def _question(rows: Sequence[dict], now: datetime) -> dict[str, Any]:
    """One distinct question from its ledger rows, oldest first.

    The outcome is how the latest ask ended: an earlier answer does not stand
    for a question that was asked again and then replaced, closed or left open.
    """

    latest = rows[-1]
    paged_since: datetime | None = None  # when the page that is still unanswered began
    waited: float | None = None          # how long the latest row's human answer took
    for row in rows:
        if row["paged"] and paged_since is None:
            paged_since = row["created_at"]
        if row["status"] == "answered":
            waited = None if row["auto_accepted"] else _seconds(paged_since, row["answered_at"])
            paged_since = None           # a later row starts a new ask
    if latest["status"] == "open":
        outcome = "waiting"
    elif latest["status"] == "answered":
        outcome = "auto_accepted" if latest["auto_accepted"] else "answered"
    elif latest["status"] == "resume_pending":
        outcome = "harbor_pending"
    elif latest["status"] == "superseded":
        # Also a Harbor fix that was still pending when the builder asked something else.
        outcome = "superseded"
    elif not latest["paged"]:
        outcome = "settled_by_harbor"
    else:
        outcome = "closed"
    waiting = _seconds(paged_since or latest["created_at"], now) if outcome == "waiting" else None
    return {
        "escalation": latest["id"], "ticket": latest["ticket"], "kind": latest["kind"],
        "category": category(latest["kind"]), "question": latest["question"], "rows": len(rows),
        "reached_human": any(row["paged"] for row in rows), "outcome": outcome,
        "answer_wait_seconds": waited if outcome == "answered" else None, "waiting_seconds": waiting,
    }


def collect(connection: sqlite3.Connection, *, project: str | None = None, since: str | None = None,
            now: datetime | None = None) -> dict[str, Any]:
    """The report as plain data. Never writes: it runs on a read-only connection.

    ``since`` is an ISO UTC timestamp (see ``harbor.decision_risk.parse_since``);
    only rows recorded at or after it are read. ``project`` keeps the tickets
    the ledger observed in that project.
    """

    now = now or datetime.now(timezone.utc)
    tables = _tables(connection)
    rows = _rows(connection, tables, project, since, _auto_accepted(connection, tables)) if "escalations" in tables else []
    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        grouped.setdefault((row["ticket"], question_hash(row["question"])), []).append(row)
    questions = [_question(group, now) for group in grouped.values()]
    reached = [item for item in questions if item["reached_human"]]
    waits = [item["answer_wait_seconds"] for item in questions if item["answer_wait_seconds"] is not None]
    waiting = sorted((item for item in questions if item["outcome"] == "waiting"),
                     key=lambda item: -(item["waiting_seconds"] or 0.0))
    kinds: dict[str, dict[str, Any]] = {}
    for item in questions:
        entry = kinds.setdefault(item["kind"], {
            "kind": item["kind"], "category": item["category"], "rows": 0, "questions": 0, "reached_human": 0,
            **{name: 0 for name, _ in OUTCOMES},
        })
        entry["rows"] += item["rows"]
        entry["questions"] += 1
        entry["reached_human"] += int(item["reached_human"])
        entry[item["outcome"]] += 1
    return {
        "project": project, "since": since, "rows": len(rows), "questions": len(questions),
        "reached_human": len(reached),
        "reached_human_by_category": {name: sum(1 for item in reached if item["category"] == name)
                                      for name, _ in CATEGORIES},
        "settled_without_human": len(questions) - len(reached),
        "outcomes": {name: sum(1 for item in questions if item["outcome"] == name) for name, _ in OUTCOMES},
        "answer_wait_seconds": {"median": statistics.median(waits) if waits else None,
                                "longest": max(waits) if waits else None, "answers": len(waits)},
        "by_kind": sorted(kinds.values(), key=lambda entry: (-entry["reached_human"], -entry["questions"], entry["kind"])),
        "waiting": waiting,
    }


def _table(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    cells = [[str(cell) for cell in row] for row in rows]
    widths = [max(len(header[i]), *(len(row[i]) for row in cells)) for i in range(len(header))]

    def line(row: Sequence[str]) -> str:
        # Text columns (kind, category) align left; counts align right.
        return "  ".join(cell.ljust(widths[i]) if i < 2 else cell.rjust(widths[i]) for i, cell in enumerate(row)).rstrip()

    return [line(header), *(line(row) for row in cells)]


def format_report(report: dict[str, Any]) -> str:
    """Human-readable report."""

    scope = ", ".join(filter(None, [report.get("project") or "all projects",
                                    f"since {report['since']}" if report.get("since") else ""]))
    if not report["questions"]:
        return f"No escalations recorded ({scope})."
    outcomes = report["outcomes"]
    waits = report["answer_wait_seconds"]
    lines = [
        f"Escalations ({scope}): {report['rows']} recorded for {report['questions']} distinct questions",
        f"Reached a human: {report['reached_human']} of {report['questions']} questions",
    ]
    for name, meaning in CATEGORIES:
        lines.append(f"  {name:<9}{report['reached_human_by_category'][name]:>4}   {meaning}")
    lines.append(f"Never reached a human: {report['settled_without_human']}")
    lines.append("How the questions ended:")
    for name, label in OUTCOMES:
        text = f"  {label}: {outcomes[name]}"
        if name == "answered" and waits["answers"]:
            text += f" (median wait {duration(waits['median'])}, longest {duration(waits['longest'])})"
        if name == "waiting" and report["waiting"]:
            text += f" (oldest {duration(report['waiting'][0]['waiting_seconds'])})"
        lines.append(text)
    lines.append("")
    lines += _table(
        ("Kind", "Category", "Rows", "Questions", "Reached a human", "Answered", "Waiting"),
        [(entry["kind"], entry["category"], entry["rows"], entry["questions"], entry["reached_human"],
          entry["answered"], entry["waiting"]) for entry in report["by_kind"]],
    )
    if report["waiting"]:
        lines += ["", "Waiting on a human now, oldest first:"]
        for item in report["waiting"]:
            question = " ".join(item["question"].split())
            if len(question) > QUESTION_PREVIEW:
                question = question[:QUESTION_PREVIEW - 1].rstrip() + "…"
            lines.append(f"  #{item['escalation']} {item['ticket'] or '-'} {item['kind']} ({item['category']}) · "
                         f"waiting {duration(item['waiting_seconds'])}")
            lines.append(f"    {question}")
    lines += ["", "The kind is the one the builder reported; Harbor does not verify it."]
    return "\n".join(lines)


__all__ = ["CATEGORIES", "OUTCOMES", "category", "collect", "duration", "format_report"]

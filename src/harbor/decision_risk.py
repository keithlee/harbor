"""Risk classification and the audit ledger for auto-accepted decisions.

Before Harbor auto-accepts a builder's recommended first option it classifies
the risk of every option the blocker shows as ``low``, ``medium`` or
``high``, with the rules that matched.  Only a ``low`` first option is
auto-accepted; ``medium`` and ``high`` stay with a human, as before.  Every
classification Harbor makes for an auto-accept candidate is written to the
``decision_audit`` table, accepted or escalated, so the owner can audit it
later (``harbor decisions audit``) and tune the rules (``[decisions.risk]``).

The rules are deterministic word and flag checks.  They explain themselves
(each match names its rule and keyword) but they match words, not meaning:

* **high** -- the blocker touches or names a protected path; the text is about
  merging, approving (``lgtm``), lowering a gate, or widening the builder's
  permissions or sandbox; it involves secrets, credentials, money or deleting
  data; it is destructive or irreversible; it deploys, releases or pushes; or
  it matches a configured ``high_keywords`` entry.
* **medium** -- uncertain or consequential: the changed paths could not be
  observed; the option is not plain prose; it is long; it changes a data
  model, public interface, dependency or configuration; or it matches a
  configured ``medium_keywords`` entry.
* **low** -- no rule above matched.  A configured ``low_patterns`` regex that
  matches the option lowers ``medium`` to ``low`` (never ``high``, and never
  the unobserved-paths rule).
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

RISK_LEVELS = ("low", "medium", "high")
RISK_SETTING = "decisions.risk"
RISK_KEYS = frozenset({"high_keywords", "medium_keywords", "low_patterns"})
MAX_RULE_ENTRIES = 100
MAX_RULE_LENGTH = 200
# More words than this and Harbor cannot vouch that the option is one small,
# reversible choice.
LONG_OPTION_WORDS = 25

# Destructive or irreversible actions, and outward-facing sends.
_IRREVERSIBLE_RE = re.compile(
    r"\b(?:irreversibl\w*|permanent\w*|cannot be undone|cant be undone|no way back|one way door|"
    r"destroy\w*|erase\w*|nuke\w*|rotat(?:e|es|ed|ing)|revok\w*|expos(?:e|es|ed|ing)|leak\w*|"
    r"send(?:s|ing)? (?:an )?emails?|email (?:all|every)\w*|notify (?:all|every)\w*|announc\w*|"
    r"migrat(?:e|es|ed|ing) (?:the )?production)\b"
)
# Consequential but often reversible: data model, public interface,
# dependencies and configuration.
_INTERFACE_RE = re.compile(
    r"\b(?:migrat\w*|schema\w*|database\w*|columns?|tables?|api|apis|endpoint\w*|contract\w*|public|dependenc\w*|"
    r"librar\w*|packages?|install\w*|versions?|config|configs|configuration\w*|settings?|"
    r"security|privacy|pii|personal data|user data|analytics|tracking|telemetry)\b"
)


@dataclass(frozen=True)
class RiskRules:
    """``[decisions.risk]``: the owner's tuning of the classifier."""

    high_keywords: tuple[str, ...] = ()
    medium_keywords: tuple[str, ...] = ()
    low_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class RiskMatch:
    level: str
    rule: str
    reason: str


@dataclass(frozen=True)
class RiskClassification:
    level: str
    matches: tuple[RiskMatch, ...] = ()

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(match.reason for match in self.matches)

    @property
    def rules(self) -> tuple[str, ...]:
        return tuple(match.rule for match in self.matches)

    def summary(self) -> str:
        return "; ".join(self.reasons) or "no risk rule matched"

    def as_dict(self) -> dict[str, Any]:
        return {"risk": self.level, "rules": list(self.rules), "reasons": list(self.reasons)}


def _strings(section: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = section.get(key, [])
    if not isinstance(value, list) or len(value) > MAX_RULE_ENTRIES:
        raise ValueError(f"{RISK_SETTING}.{key} must be a list of at most {MAX_RULE_ENTRIES} strings")
    for item in value:
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_RULE_LENGTH:
            raise ValueError(
                f"{RISK_SETTING}.{key} entries must be nonempty strings of at most {MAX_RULE_LENGTH} characters"
            )
    return tuple(value)


def rules_from_config(decisions: Mapping[str, Any] | None) -> RiskRules:
    """Validate ``[decisions.risk]`` and return the rules; fails closed on any bad value."""

    from harbor.auto_accept import _norm

    section = (decisions or {}).get("risk", {})
    if not isinstance(section, Mapping):
        raise ValueError(f"[{RISK_SETTING}] must be a table")
    unknown = sorted(set(section) - RISK_KEYS)
    if unknown:
        raise ValueError(f"unknown {RISK_SETTING} setting(s): {', '.join(unknown)}")
    high = _strings(section, "high_keywords")
    medium = _strings(section, "medium_keywords")
    low = _strings(section, "low_patterns")
    for key, words in (("high_keywords", high), ("medium_keywords", medium)):
        for word in words:
            if not _norm(word):
                raise ValueError(f"{RISK_SETTING}.{key} entry {word!r} has no letters or digits")
    for pattern in low:
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"{RISK_SETTING}.low_patterns entry {pattern!r} is not a valid regex: {exc}") from exc
    return RiskRules(high, medium, low)


def _keyword_re(words: Iterable[str]) -> re.Pattern[str] | None:
    from harbor.auto_accept import _norm

    terms = sorted({_norm(word) for word in words if _norm(word)}, key=len, reverse=True)
    if not terms:
        return None
    return re.compile(r"\b(?:" + "|".join(re.escape(term) for term in terms) + r")\b")


def classify_text(
    option: str,
    *,
    question: str = "",
    recommendation: str = "",
    rules: RiskRules = RiskRules(),
    protected: bool = False,
    paths_unknown: bool = False,
) -> RiskClassification:
    """Classify one option.

    The high-risk topic rules (gates and permissions, secrets, money,
    deletion, irreversible actions, configured high keywords) read the
    question, the recommendation and the option: an option is read in its
    context.  The action-word and medium rules read the option and the
    recommendation only, as the plain-prose rules always have.
    """

    from harbor import auto_accept as aa

    raw = f"{question} {recommendation} {option}".strip()
    text = aa._norm(raw)
    own = aa._norm(f"{recommendation} {option}")
    option_text = aa._norm(option)
    matches: list[RiskMatch] = []

    def add(level: str, rule: str, reason: str) -> None:
        matches.append(RiskMatch(level, rule, reason))

    if protected:
        add("high", "protected_path", "the blocker touches or names a protected path")
    match = aa._GATE_RE.search(text)
    if match:
        add("high", "merge_approval_gate_or_permissions",
            f"the option may be about merging or lowering a gate, approving, or widening the builder's "
            f"permissions (keyword {match.group(0)!r})")
    match = aa._SENSITIVE_RE.search(text) or aa._DOTENV_RE.search(raw)
    if match:
        add("high", "secrets_money_or_deletion",
            f"the option may involve secrets, credentials, money or deleting data (keyword {match.group(0)!r})")
    match = _IRREVERSIBLE_RE.search(text)
    if match:
        add("high", "destructive_or_irreversible", f"the option may be destructive or irreversible "
            f"(keyword {match.group(0)!r})")
    match = aa._ACTION_WORD_RE.search(own)
    if match:
        add("high", "deploy_release_or_destructive_action",
            f"the option names a delivery, release, destructive, money, credential or gate action "
            f"(keyword {match.group(0)!r})")
    extra = _keyword_re(rules.high_keywords)
    match = extra.search(text) if extra else None
    if match:
        add("high", "configured_high_keyword", f"configured high-risk keyword {match.group(0)!r} "
            f"({RISK_SETTING}.high_keywords)")

    if paths_unknown:
        add("medium", "paths_unknown", "Harbor could not observe the worktree's changed paths, so the risk is uncertain")
    prose = aa.plain_prose_reason(option)
    if prose and not prose.startswith("it mentions"):
        add("medium", "not_plain_prose", f"uncertain: the option {prose[3:] if prose.startswith('it ') else prose}")
    if len(option_text.split()) > LONG_OPTION_WORDS:
        add("medium", "long_option", f"uncertain: the option is longer than {LONG_OPTION_WORDS} words")
    # Only outside a gate context: when the gate rule matched, the word is
    # already explained (and high), so this reason would be false.
    in_gate_context = any(item.rule == "merge_approval_gate_or_permissions" for item in matches)
    match = None if in_gate_context else aa.AMBIGUOUS_GATE_WORD_RE.search(own)
    if match:
        add("medium", "ambiguous_gate_word",
            f"the option uses a word that can be about a gate or access (keyword {match.group(0)!r}) "
            "outside a gate context")
    match = _INTERFACE_RE.search(own)
    if match:
        add("medium", "interface_data_or_dependency",
            f"the option may change a data model, public interface, dependency or configuration "
            f"(keyword {match.group(0)!r})")
    extra = _keyword_re(rules.medium_keywords)
    match = extra.search(own) if extra else None
    if match:
        add("medium", "configured_medium_keyword", f"configured medium-risk keyword {match.group(0)!r} "
            f"({RISK_SETTING}.medium_keywords)")

    if any(item.level == "high" for item in matches):
        return RiskClassification("high", tuple(matches))
    if matches:
        lowerable = all(item.rule != "paths_unknown" for item in matches)
        for pattern in rules.low_patterns:
            if lowerable and re.search(pattern, option, re.IGNORECASE):
                note = RiskMatch("low", "configured_low_pattern",
                                 f"configured low-risk pattern {pattern!r} lowered medium to low "
                                 f"({RISK_SETTING}.low_patterns)")
                return RiskClassification("low", (*matches, note))
        return RiskClassification("medium", tuple(matches))
    return RiskClassification("low", (RiskMatch("low", "no_risk_rule", "no high- or medium-risk rule matched"),))


def classify_options(
    blocker: Mapping[str, Any], *, rules: RiskRules = RiskRules(), protected: bool = False,
    paths_unknown: bool = False,
) -> list[dict[str, Any]]:
    """Every option the blocker shows, with its classification.

    Option 1 is read with the question and recommendation as context, and
    carries the blocker-wide flags (protected paths, unobserved paths).  The
    others are read with the question only.
    """

    options = [str(item) for item in blocker.get("options") or [] if isinstance(item, str)]
    question = str(blocker.get("question") or "")
    recommendation = str(blocker.get("recommendation") or "")
    out = []
    for index, option in enumerate(options):
        first = index == 0
        result = classify_text(
            option, question=question, recommendation=recommendation if first else "", rules=rules,
            protected=protected, paths_unknown=paths_unknown and first,
        )
        out.append({"index": index, "option": option, **result.as_dict()})
    return out


def describe_rules(rules: RiskRules) -> str:
    """One ``harbor doctor`` line with the effective rules."""

    def listed(values: Sequence[str]) -> str:
        return ", ".join(repr(value) for value in values) if values else "none"

    return (
        "Auto-accept risk rules: only low risk is auto-accepted · high: protected paths, merge/approval/gates, "
        "permissions/sandbox, secrets/credentials, money, deletion, destructive or irreversible, "
        f"deploy/release/push; extra high_keywords: {listed(rules.high_keywords)} · medium: unobserved paths, "
        f"not plain prose, over {LONG_OPTION_WORDS} words, data model/public interface/dependency/configuration, "
        "ambiguous gate words outside a gate context (skip, ignore, access, automatically, tier, check, review, "
        "test, verify); "
        f"extra medium_keywords: {listed(rules.medium_keywords)} · low_patterns (lower medium to low): "
        f"{listed(rules.low_patterns)} · every decision is recorded (harbor decisions audit)"
    )


# --------------------------------------------------------------------------
# Audit ledger
# --------------------------------------------------------------------------

DECISIONS = ("auto_accepted", "escalated")


def initialize(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS decision_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT,
            ticket TEXT NOT NULL,
            escalation_id INTEGER,
            run_id TEXT,
            source TEXT NOT NULL,
            kind TEXT,
            question TEXT,
            options_json TEXT NOT NULL,
            chosen_index INTEGER,
            chosen_option TEXT,
            risk TEXT NOT NULL,
            rules_json TEXT NOT NULL,
            reasons_json TEXT NOT NULL,
            decision TEXT NOT NULL,
            decision_reason TEXT,
            at TEXT NOT NULL
        )"""
    )
    connection.execute("CREATE INDEX IF NOT EXISTS decision_audit_at_idx ON decision_audit(at)")
    connection.commit()


def _connection(db: Any) -> sqlite3.Connection | None:
    if isinstance(db, sqlite3.Connection):
        return db
    connection = getattr(db, "connection", None)
    return connection if isinstance(connection, sqlite3.Connection) else None


def _locked(db: Any):
    """``HarborDB._lock`` when there is one, so audit writes never interleave with the ledger's own."""
    from contextlib import nullcontext

    lock = getattr(db, "_lock", None)
    return lock if lock is not None else nullcontext()


def record(
    db: Any,
    *,
    project: str | None,
    ticket: str,
    escalation_id: Any,
    run_id: str | None,
    source: str,
    blocker: Mapping[str, Any],
    options: list[dict[str, Any]],
    classification: RiskClassification,
    decision: str,
    reason: str = "",
) -> int | None:
    """Write one audit row; returns its id (``None`` without a ledger)."""

    if decision not in DECISIONS:
        raise ValueError(f"unknown decision {decision!r}")
    connection = _connection(db)
    if connection is None:
        return None
    initialize(connection)
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    chosen = options[0]["option"] if options else None
    with _locked(db), connection:
        cursor = connection.execute(
            "INSERT INTO decision_audit(project, ticket, escalation_id, run_id, source, kind, question, options_json, "
            "chosen_index, chosen_option, risk, rules_json, reasons_json, decision, decision_reason, at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                project or None, str(ticket), int(escalation_id) if escalation_id is not None else None,
                str(run_id or "") or None, source, str(blocker.get("kind") or "") or None,
                str(blocker.get("question") or ""), json.dumps(options, ensure_ascii=False),
                0 if options else None, chosen, classification.level, json.dumps(list(classification.rules)),
                json.dumps(list(classification.reasons), ensure_ascii=False), decision, reason or None, now,
            ),
        )
    return int(cursor.lastrowid)


def update(db: Any, audit_id: int | None, *, decision: str, reason: str) -> None:
    """Correct a row whose decision changed before the hand-off (withdrawn, refused at launch)."""

    connection = _connection(db)
    if connection is None or audit_id is None:
        return
    if decision not in DECISIONS:
        raise ValueError(f"unknown decision {decision!r}")
    with _locked(db), connection:
        connection.execute(
            "UPDATE decision_audit SET decision = ?, decision_reason = ? WHERE id = ?",
            (decision, reason or None, int(audit_id)),
        )


def parse_since(value: str | None, *, now: datetime | None = None) -> str | None:
    """``7d``, ``12h``, ``30m`` or an ISO date/time, as an ISO UTC timestamp."""

    if not value:
        return None
    now = now or datetime.now(timezone.utc)
    relative = re.fullmatch(r"(\d+)([dhm])", value.strip())
    if relative:
        amount, unit = int(relative.group(1)), relative.group(2)
        delta = {"d": timedelta(days=amount), "h": timedelta(hours=amount), "m": timedelta(minutes=amount)}[unit]
        return (now - delta).isoformat(timespec="seconds")
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError(f"--since must be like 7d, 12h, 30m or an ISO date: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def records(
    db: Any, *, project: str | None = None, since: str | None = None, risk: str | None = None,
) -> list[dict[str, Any]]:
    """Audit rows, oldest first, with the delivery state of auto-accepted ones.

    Read-only: it never creates a table, so it can run on a read-only
    connection; a ledger without ``decision_audit`` has no records.
    """

    connection = _connection(db)
    if connection is None:
        return []
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "decision_audit" not in tables:
        return []
    if "auto_accepts" in tables:
        delivered_sql = (
            "(SELECT r.delivered FROM auto_accepts r WHERE r.escalation_id = a.escalation_id AND r.source = a.source "
            " ORDER BY r.id DESC LIMIT 1), "
            "(SELECT COUNT(*) FROM auto_accepts r WHERE r.escalation_id = a.escalation_id AND r.source = a.source) "
        )
    else:
        delivered_sql = "NULL, 0 "
    where, args = [], []
    if project:
        where.append("a.project = ?")
        args.append(project)
    if since:
        where.append("a.at >= ?")
        args.append(since)
    if risk:
        if risk not in RISK_LEVELS:
            raise ValueError(f"--risk must be one of {', '.join(RISK_LEVELS)}")
        where.append("a.risk = ?")
        args.append(risk)
    sql = (
        "SELECT a.id, a.project, a.ticket, a.escalation_id, a.run_id, a.source, a.kind, a.question, a.options_json, "
        "a.chosen_index, a.chosen_option, a.risk, a.rules_json, a.reasons_json, a.decision, a.decision_reason, a.at, "
        + delivered_sql + "FROM decision_audit a" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY a.at, a.id"
    )
    out = []
    for row in connection.execute(sql, args).fetchall():
        (audit_id, project_name, ticket, escalation_id, run_id, source, kind, question, options_json, chosen_index,
         chosen_option, level, rules_json, reasons_json, decision, decision_reason, at, delivered, receipts) = row
        if decision != "auto_accepted":
            delivery = "n/a"
        elif not receipts:
            delivery = "not recorded"
        else:
            delivery = {1: "delivered", 0: "not delivered"}.get(delivered, "in flight")
        out.append({
            "id": audit_id, "project": project_name, "ticket": ticket, "escalation_id": escalation_id,
            "run_id": run_id, "source": source, "kind": kind, "question": question,
            "options": json.loads(options_json), "chosen_index": chosen_index, "chosen_option": chosen_option,
            "risk": level, "rules": json.loads(rules_json), "reasons": json.loads(reasons_json),
            "decision": decision, "decision_reason": decision_reason, "delivery": delivery, "at": at,
        })
    return out


def format_records(rows: list[dict[str, Any]]) -> str:
    """Human-readable audit listing."""

    if not rows:
        return "No auto-accept decisions recorded."
    lines = []
    for row in rows:
        escalation = f"escalation #{row['escalation_id']}" if row["escalation_id"] is not None else "no escalation"
        lines.append(
            f"#{row['id']} {row['at']} {row['project'] or '-'} {row['ticket']} ({escalation}, {row['source']}): "
            f"{row['decision']} · risk {row['risk']} · delivery {row['delivery']}"
        )
        lines.append(f"  Question: {row['question']}")
        for option in row["options"]:
            marker = "*" if option.get("index") == row["chosen_index"] else " "
            lines.append(f"  {marker} option {option['index'] + 1} [{option['risk']}]: {option['option']}")
        lines.append(f"  Rules: {', '.join(row['rules']) or '-'}")
        for reason in row["reasons"]:
            lines.append(f"    - {reason}")
        if row["decision_reason"]:
            lines.append(f"  Decision reason: {row['decision_reason']}")
    return "\n".join(lines)


__all__: Sequence[str] = (
    "DECISIONS", "RISK_LEVELS", "RiskClassification", "RiskMatch", "RiskRules", "classify_options",
    "classify_text", "describe_rules", "format_records", "parse_since", "record", "records", "rules_from_config",
    "update",
)

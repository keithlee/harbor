"""Project configuration and the small Markdown format used by Harbor.

The project file is deliberately data-only.  A project's delivery skill remains an
opaque string to the supervisor; Phase 1 only needs the scope and polling settings.
"""

from __future__ import annotations

from harbor.clients.linear import DEFAULT_LINEAR_API_URL
from harbor.recovery import BlockerPolicy

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping, Sequence

from .pipeline import (
    DEFAULT_BASE_BRANCH,
    DEFAULT_BOT_REWORK_CAP,
    DEFAULT_BUILDER_EFFORT,
    DEFAULT_BUILDER_MODEL,
    DEFAULT_DEADLINE_MINUTES,
    DEFAULT_DISK_FLOOR_GB,
    DEFAULT_FIRST_MATE_EFFORT,
    DEFAULT_FIRST_MATE_MODEL,
    DEFAULT_HEARTBEAT_SECONDS,
    DEFAULT_SKILL,
    DEFAULT_WORKTREE_ROOT,
    PipelineConfig,
    VALID_EFFORTS,
    load_projects,
    parse_pipeline_markdown as parse_pipeline_settings,
)


POLL_STATES = ("Todo", "In Progress", "In Review", "Blocked", "Human Review")
DISPATCH_STATES = ("Todo",)


def _as_bool(value: str, default: bool) -> bool:
    value = value.strip().lower()
    if value in {"true", "yes", "on", "1"}:
        return True
    if value in {"false", "no", "off", "0"}:
        return False
    return default


def _split_list(text: str | Sequence[str] | None) -> tuple[str, ...]:
    """Split a bracketed list on commas that are not inside a quoted item.

    Required check names may contain commas, so a naive ``split(",")`` can
    silently turn one check into several that can never all be observed.
    """

    if text is None:
        return ()
    if not isinstance(text, str):
        # Already a sequence (a parsed config value or a dataclass default).
        return tuple(str(item).strip() for item in text if str(item).strip())
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    items: list[str] = []
    buffer: list[str] = []
    quote: str | None = None
    for char in text:
        if quote is not None:
            if char == quote:
                quote = None
            else:
                buffer.append(char)
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char == ",":
            item = "".join(buffer).strip()
            if item:
                items.append(item)
            buffer = []
            continue
        buffer.append(char)
    trailing = "".join(buffer).strip()
    if trailing:
        items.append(trailing)
    return tuple(items)


def _as_list(value: str, default: Sequence[str]) -> tuple[str, ...]:
    return _split_list(value) or tuple(default)


def parse_pipeline_markdown(text: str, *, defaults: Mapping[str, object] | None = None) -> dict[str, object]:
    """Parse scalar scope keys from ``pipeline.md``.

    Both the plan's ``key: value`` notation and a Markdown table row such as
    ``| dispatch_states | [Todo] |`` are accepted.  Unknown keys are ignored so
    teams can add skill-specific settings without making Harbor parse them.
    """

    result: dict[str, object] = dict(defaults or {})
    scalar: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("<!--"):
            continue
        table = re.match(r"^\|\s*([A-Za-z][\w-]*)\s*\|\s*(.*?)\s*\|?\s*$", line)
        if table:
            scalar[table.group(1).replace("-", "_")] = table.group(2).split(" #", 1)[0].strip()
            continue
        match = re.match(r"^(?:[-*]\s*)?([A-Za-z][\w-]*)\s*:\s*(.*?)\s*$", line)
        if match:
            scalar[match.group(1).replace("-", "_")] = match.group(2).split(" #", 1)[0].strip().strip('`')

    if "dispatch_states" in scalar:
        result["dispatch_states"] = _as_list(scalar["dispatch_states"], DISPATCH_STATES)
    if "poll_states" in scalar:
        result["poll_states"] = _as_list(scalar["poll_states"], POLL_STATES)
    if "hold_all" in scalar:
        result["hold_all"] = _as_bool(scalar["hold_all"], bool(result.get("hold_all", True)))
    if "poll_interval_seconds" in scalar:
        try:
            result["poll_interval_seconds"] = float(scalar["poll_interval_seconds"])
        except ValueError:
            pass
    if "poll_interval" in scalar:
        try:
            result["poll_interval_seconds"] = float(scalar["poll_interval"])
        except ValueError:
            pass
    if "linear_project_slug" in scalar:
        result["linear_project_slug"] = scalar["linear_project_slug"]
    if "project_slug" in scalar:
        result["linear_project_slug"] = scalar["project_slug"]
    if "slug" in scalar:
        result["linear_project_slug"] = scalar["slug"]
    if "linear_team" in scalar:
        result["linear_team"] = scalar["linear_team"]
    if "team" in scalar:
        result["linear_team"] = scalar["team"]
    if "api_url" in scalar:
        result["linear_api_url"] = scalar["api_url"]
    # Keep this historical parser's scope behavior while exposing the newer
    # model/heartbeat fields to callers that import it directly.
    parsed_settings = parse_pipeline_settings(text, defaults=result)
    for key in (
        "builder_provider",
        "firstmate_provider",
        "builder_model",
        "builder_fallback_models",
        "firstmate_fallback_models",
        "builder_effort",
        "firstmate_model",
        "firstmate_effort",
        "heartbeat_seconds",
        "poll_interval_seconds",
        "linear_project_slug",
        "linear_projects",
        "linear_team",
        "linear_api_url",
        "dispatch_states",
        "poll_states",
        "hold_all",
        "github_repository",
        "required_checks",
        "bot_rework_cap",
        "skill",
        "deadline_minutes",
        "disk_floor_gb",
        "base_branch",
        "worktree_root",
        "hold",
        "hold_all",
        "install_command",
        "workflow_path",
        "playwright_browser_image",
    ):
        if key in parsed_settings:
            result[key] = parsed_settings[key]
    return result


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    linear_project_slug: str
    # Additional Linear projects to include in the same poll.  Adding a
    # project is a config edit, never a code change; the query stays one
    # request regardless of how many are listed.
    linear_projects: tuple[str, ...] = ()
    linear_team: str = ""
    repo_path: Path = field(default_factory=lambda: Path.cwd())
    pipeline_path: Path | None = None
    registry_path: Path | None = None
    # GitHub settings (``github_repository``, ``required_checks``,
    # ``bot_rework_cap``) that a non-empty registry cell set.  Only these win
    # over the pipeline file in ``PipelineProfile.from_project``; a value that
    # came from the pipeline or a default leaves the profile's own parse alone.
    registry_github_keys: frozenset[str] = frozenset()
    linear_api_url: str = DEFAULT_LINEAR_API_URL
    # GitHub GraphQL endpoint set in the project registry (``github_api_url``,
    # or its aliases ``github_graphql_url`` / ``github_endpoint``).  Empty
    # means the registry does not set it, so ``PipelineProfile.from_project``
    # reads the pipeline file and then the GitHub.com default.  When set, it
    # wins over the pipeline file, like ``linear_api_url``.
    github_api_url: str = ""
    # Name of the environment variable holding the project's GitHub token, set
    # in the project registry (never the token itself). Empty means the
    # registry does not set it; the pipeline file may (see harbor.github_token).
    github_token_env: str = ""
    poll_states: tuple[str, ...] = POLL_STATES
    dispatch_states: tuple[str, ...] = DISPATCH_STATES
    poll_interval_seconds: float = 60.0
    hold_all: bool = True
    # Model and heartbeat values are read from the project pipeline document.
    # Defaults preserve the MVP contract while keeping direct test fixtures
    # and embedders source-compatible with Phase 1.
    builder_provider: str = "codex"
    firstmate_provider: str = "codex"
    builder_model: str = DEFAULT_BUILDER_MODEL
    builder_fallback_models: tuple[str, ...] = ()
    firstmate_fallback_models: tuple[str, ...] = ()
    builder_effort: str = DEFAULT_BUILDER_EFFORT
    firstmate_model: str = DEFAULT_FIRST_MATE_MODEL
    firstmate_effort: str = DEFAULT_FIRST_MATE_EFFORT
    heartbeat_seconds: float = DEFAULT_HEARTBEAT_SECONDS
    skill: str = DEFAULT_SKILL
    deadline_minutes: float = DEFAULT_DEADLINE_MINUTES
    # Free GB required before a builder worktree is created.
    disk_floor_gb: float = DEFAULT_DISK_FLOOR_GB
    base_branch: str = DEFAULT_BASE_BRANCH
    worktree_root: str = DEFAULT_WORKTREE_ROOT
    github_repository: str = ""
    required_checks: tuple[str, ...] = ()
    bot_rework_cap: int = DEFAULT_BOT_REWORK_CAP
    # Opaque to Harbor: it runs this in a new worktree, nothing more.
    install_command: str | None = None
    workflow_path: str | None = None
    playwright_browser_image: str | None = None
    # ``hold_all`` predates the project pipeline contract.  Accept both
    # spellings at construction time so parsed mappings from older embedders
    # remain source-compatible, then keep them synchronized.
    blocker_policy: BlockerPolicy = field(default_factory=BlockerPolicy)
    hold: bool | None = None

    def __post_init__(self) -> None:
        from harbor.runner.playwright import validate_image
        validate_image(self.playwright_browser_image)
        # Credentials come from the environment, never from an endpoint's
        # userinfo, which httpx would repeat in every request error.
        from harbor.github_rest import TOKEN_HINT
        from harbor.url_credentials import reject_userinfo
        reject_userinfo(self.linear_api_url, "Linear API", "LINEAR_API_KEY or HARBOR_LINEAR_API_KEY")
        reject_userinfo(self.github_api_url, "GitHub API", TOKEN_HINT)
        configured = self.hold_all if self.hold is None else bool(self.hold)
        object.__setattr__(self, "hold_all", configured)
        object.__setattr__(self, "hold", configured)
        object.__setattr__(self, "linear_projects", _split_list(self.linear_projects))
        from harbor.model_policy import validate_fallbacks
        for prefix in ("builder", "firstmate"):
            provider = getattr(self, prefix + "_provider")
            if provider not in {"codex", "claude"}:
                raise ValueError(f"invalid {prefix}_provider: use codex or claude")
            if provider == "claude" and getattr(self, prefix + "_model").startswith("gpt-"):
                raise ValueError(f"configure {prefix}_model explicitly for Claude Code")
            key = prefix + "_fallback_models"
            object.__setattr__(self, key, validate_fallbacks(getattr(self, prefix + "_model"), getattr(self, key)))

    @property
    def linear_project_scope(self) -> tuple[str, ...]:
        """Every Linear project slug this Harbor instance polls.

        ``linear_project_slug`` is the primary project and stays required, so
        an existing single-project config keeps working untouched.  Listing
        more in ``linear_projects`` widens the same single GraphQL request.
        """

        scope: list[str] = []
        for slug in (self.linear_project_slug, *self.linear_projects):
            text = str(slug).strip()
            if text and text not in scope:
                scope.append(text)
        return tuple(scope)

    @property
    def project_slug(self) -> str:
        """Alias useful to callers that use Linear's terminology."""

        return self.linear_project_slug

    @property
    def first_mate_model(self) -> str:
        return self.firstmate_model

    @property
    def first_mate_effort(self) -> str:
        return self.firstmate_effort

    @property
    def planner_model(self) -> str:
        return self.firstmate_model

    @property
    def planner_effort(self) -> str:
        return self.firstmate_effort

    @property
    def heartbeat_interval_seconds(self) -> float:
        return self.heartbeat_seconds

    @property
    def deadline_seconds(self) -> float:
        return self.deadline_minutes * 60.0

    @property
    def github_repo(self) -> str:
        return self.github_repository

    @property
    def pipeline_config(self) -> PipelineConfig:
        return PipelineConfig(
            builder_provider=self.builder_provider,
            firstmate_provider=self.firstmate_provider,
            builder_model=self.builder_model,
            builder_fallback_models=self.builder_fallback_models,
            firstmate_fallback_models=self.firstmate_fallback_models,
            builder_effort=self.builder_effort,
            firstmate_model=self.firstmate_model,
            firstmate_effort=self.firstmate_effort,
            heartbeat_seconds=self.heartbeat_seconds,
            poll_interval_seconds=self.poll_interval_seconds,
            skill=self.skill,
            deadline_minutes=self.deadline_minutes,
            disk_floor_gb=self.disk_floor_gb,
            base_branch=self.base_branch,
            worktree_root=self.worktree_root,
            github_repository=self.github_repository,
            required_checks=self.required_checks,
            bot_rework_cap=self.bot_rework_cap,
            hold=self.hold,
            blocker_policy=self.blocker_policy,
        )

    @classmethod
    def from_pipeline(cls, name: str, path: Path, **overrides: object) -> "ProjectConfig":
        explicit_slug = overrides.pop("linear_project_slug", None)
        explicit_team = overrides.pop("linear_team", None)
        values: dict[str, object] = {
            "linear_project_slug": "",
            "linear_team": "",
            "repo_path": path.parent.parent,
            "pipeline_path": path,
        }
        values.update(parse_pipeline_markdown(path.read_text(encoding="utf-8"), defaults=values))
        pipeline = PipelineConfig.from_file(path, defaults=values)
        values.update(
            {
                "builder_provider": pipeline.builder_provider,
                "firstmate_provider": pipeline.firstmate_provider,
                "builder_model": pipeline.builder_model,
                "builder_fallback_models": pipeline.builder_fallback_models,
                "firstmate_fallback_models": pipeline.firstmate_fallback_models,
                "builder_effort": pipeline.builder_effort,
                "firstmate_model": pipeline.firstmate_model,
                "firstmate_effort": pipeline.firstmate_effort,
                "heartbeat_seconds": pipeline.heartbeat_seconds,
                "poll_interval_seconds": pipeline.poll_interval_seconds,
                "skill": pipeline.skill,
                "deadline_minutes": pipeline.deadline_minutes,
                "disk_floor_gb": pipeline.disk_floor_gb,
                "base_branch": pipeline.base_branch,
                "worktree_root": pipeline.worktree_root,
                "github_repository": pipeline.github_repository,
                "required_checks": pipeline.required_checks,
                "bot_rework_cap": pipeline.bot_rework_cap,
                "blocker_policy": pipeline.blocker_policy,
                "hold_all": pipeline.hold,
                "hold": pipeline.hold,
            }
        )
        values.update(overrides)
        if explicit_slug is not None and str(explicit_slug).strip():
            values["linear_project_slug"] = explicit_slug
        if explicit_team is not None and str(explicit_team).strip():
            values["linear_team"] = explicit_team
        values["poll_states"] = tuple(values.get("poll_states", POLL_STATES))
        values["dispatch_states"] = tuple(values.get("dispatch_states", DISPATCH_STATES))
        values["required_checks"] = tuple(values.get("required_checks", ()))
        values["repo_path"] = Path(values["repo_path"])
        values["pipeline_path"] = Path(values["pipeline_path"])
        for field_name in ("linear_project_slug", "linear_team"):
            if not str(values.get(field_name, "")).strip():
                raise ValueError(f"Harbor project {name} is missing required {field_name}")
        from harbor.config.pipeline import retired_keys
        from harbor.config.workflow import MIGRATION_HINT, load_workflow, project_workflow_path
        retired = retired_keys(path.read_text(encoding="utf-8"))
        if retired:
            verb = "no longer belongs" if len(retired) == 1 else "no longer belong"
            raise ValueError(f"{path}: {', '.join(retired)} {verb} in pipeline.md; {MIGRATION_HINT}")
        workflow_path = project_workflow_path(values["repo_path"]).resolve()
        workflow = load_workflow(workflow_path)
        values["workflow_path"] = str(workflow_path)
        policy = workflow.config
        values["deadline_minutes"] = policy.get("execution",{}).get("deadline_minutes", values["deadline_minutes"])
        for settings, prefix in ((policy["roles"]["controller"], "builder"), (policy["first_mate"], "firstmate")):
            values[prefix+"_model"] = settings["model"]
            values[prefix+"_fallback_models"] = tuple(settings.get("fallback_models", ()))
            if settings.get("reasoning_effort"):
                values[prefix+"_effort"] = settings["reasoning_effort"]
        from harbor.recovery import BlockerPolicy
        recovery = policy["recovery"]
        values["blocker_policy"] = BlockerPolicy(
            retry_delays=tuple(recovery["delays_seconds"][:recovery["max_attempts"]]) if recovery["enabled"] else (),
            decision_mode=policy["decisions"]["mode"],
            unblock_attempts=values["blocker_policy"].unblock_attempts,
            authorized_authors=values["blocker_policy"].authorized_authors,
        )
        if "states" in policy:
            states = policy["states"]
            values["dispatch_states"] = tuple(states.get("ready", values["dispatch_states"]))
            values["poll_states"] = tuple(dict.fromkeys((*values["poll_states"], *states.get("ready", []), *states.get("paused", []))))
        return cls(name=name, **values)  # type: ignore[arg-type]

    @classmethod
    def from_file(cls, name: str, path: Path, **overrides: object) -> "ProjectConfig":
        return cls.from_pipeline(name, Path(path), **overrides)


def _resolve_registry_github(name: str, overrides: dict[str, object]) -> frozenset[str]:
    """Normalize the registry's GitHub columns in place; return the keys set.

    Precedence for ``github_repository``, ``required_checks`` and
    ``bot_rework_cap`` is registry -> pipeline -> default, the same as the
    endpoint columns: a non-empty registry cell wins, and an empty cell is
    dropped so it never blanks the pipeline's value.  Registry cells are raw
    strings, so they are parsed here; otherwise ``[CI, tests]`` would become
    a tuple of characters.  A ``bot_rework_cap`` that is not a non-negative
    integer fails closed rather than silently replacing the pipeline's cap.
    """

    present: set[str] = set()
    for key, aliases in (
        ("github_repository", ("github_repository", "github_repo")),
        ("required_checks", ("required_checks", "ci_required_checks")),
        ("bot_rework_cap", ("bot_rework_cap", "bot_rework_rounds")),
    ):
        value = next(
            (overrides[alias] for alias in aliases if str(overrides.get(alias) or "").strip()),
            None,
        )
        if value is None:
            overrides.pop(key, None)
            continue
        present.add(key)
        if key == "required_checks":
            overrides[key] = _split_list(value)  # type: ignore[arg-type]
        elif key == "bot_rework_cap":
            text = str(value).strip()
            if not text.isdigit():
                raise ValueError(
                    f"Harbor project {name}: registry bot_rework_cap must be a non-negative integer, got {text!r}"
                )
            overrides[key] = int(text)
        else:
            overrides[key] = str(value).strip()
    return frozenset(present)


def _parse_registry_values(name: str, overrides: dict[str, object]) -> None:
    """Type the registry's remaining raw string cells in place.

    Registry cells are always strings, so without this ``hold | false`` was
    truthy, ``[Ready]`` became a tuple of characters and ``30`` stayed a
    string.  Rules, matching the pipeline parser and the endpoint/GitHub
    columns: an empty cell is dropped (the pipeline's value, then the default,
    applies); a non-empty cell wins over the pipeline.  ``hold`` beats
    ``hold_all``, which beats ``shadow_hold``, as in the pipeline.  A value that cannot
    be parsed is an error, so an unreadable ``hold`` never releases hold.
    """

    def fail(key: str, expected: str, value: object) -> ValueError:
        return ValueError(f"Harbor project {name}: registry {key} must be {expected}, got {str(value).strip()!r}")

    for key in [key for key, value in overrides.items() if isinstance(value, str) and not value.strip()]:
        del overrides[key]
    holds = {}
    for key in ("hold", "hold_all", "shadow_hold"):
        if key in overrides:
            holds[key] = _as_bool(str(overrides[key]), None)  # type: ignore[arg-type]
            if holds[key] is None:
                raise fail(key, "true or false (yes/no, on/off, 1/0)", overrides[key])
    if holds:
        overrides["hold"] = overrides["hold_all"] = next(iter(holds.values()))
    for key in ("poll_states", "dispatch_states", "linear_projects"):
        if key in overrides:
            overrides[key] = _split_list(overrides[key])  # type: ignore[arg-type]
    for key, aliases in (
        ("poll_interval_seconds", ("poll_interval",)),
        ("heartbeat_seconds", ("heartbeat_interval",)),
        ("deadline_minutes", ()),
    ):
        column = next((column for column in (key, *aliases) if column in overrides), None)
        if column is None:
            continue
        try:
            number = float(str(overrides[column]).strip())
        except ValueError:
            number = float("nan")
        if not 0 < number < float("inf"):
            raise fail(column, "a positive number", overrides[column])
        overrides[key] = number
    for key in ("builder_effort", "firstmate_effort"):
        if key in overrides:
            effort = str(overrides[key]).strip().casefold()
            if effort not in VALID_EFFORTS:
                raise fail(key, "one of " + ", ".join(sorted(VALID_EFFORTS)), overrides[key])
            overrides[key] = effort


def get_project(name: str, *, config_root: Path | None = None) -> ProjectConfig:
    """Resolve a named project, optionally from a local config root."""

    if not name or not name.strip():
        raise ValueError("project name is required")
    normalized = name.strip().lower()

    # The registry is the source of truth for named projects.  It may be
    # selected explicitly for tests/embeddings, or via HARBOR_PROJECTS_FILE.
    # The repository-level projects.md is the normal CLI default.
    base = Path(config_root).expanduser() if config_root else Path.cwd()
    configured = os.environ.get("HARBOR_PROJECTS_FILE")
    candidates: list[Path] = []
    if configured:
        selected = Path(configured).expanduser().resolve()
        if not selected.is_file():
            raise ValueError(f"Harbor project registry does not exist: {selected}")
        candidates.append(selected)
    else:
        if config_root:
            candidates.append(base / "projects.md")
        candidates.extend(
            [
                base / "projects.md",
                Path(__file__).resolve().parents[3] / "projects.md",
            ]
        )
    seen: set[Path] = set()
    registry_loaded = False
    for registry_path in candidates:
        registry_path = registry_path.resolve()
        if registry_path in seen or not registry_path.is_file():
            continue
        seen.add(registry_path)
        try:
            definitions = load_projects(registry_path)
        except (OSError, UnicodeError):
            continue
        registry_loaded = True
        for definition in definitions:
            if definition.name.casefold() != normalized:
                continue
            pipeline = definition.pipeline_path
            if pipeline is None:
                candidate = definition.repo_path / ".harbor" / "pipeline.md"
                pipeline = candidate
            overrides: dict[str, object] = dict(definition.values)
            # Registry values are intentionally explicit and win over a
            # repository's optional pipeline file for identity/scope fields.
            for key in ("linear_project_slug", "linear_team", "poll_interval_seconds", "heartbeat_seconds"):
                if key in overrides:
                    continue
                aliases = {
                    "linear_project_slug": ("project_slug", "slug"),
                    "linear_team": ("team",),
                    "poll_interval_seconds": ("poll_interval",),
                    "heartbeat_seconds": ("heartbeat_interval",),
                }[key]
                for alias in aliases:
                    if alias in overrides:
                        overrides[key] = overrides[alias]
                        break
            # Endpoint columns may use the same aliases a pipeline file accepts.
            # Take the first one with a value; an empty cell is ignored, so it
            # never replaces the pipeline's value (or the default) with "" and
            # never hides a filled-in alias.
            for key, aliases in (
                ("linear_api_url", ("linear_api_url", "api_url")),
                ("github_api_url", ("github_api_url", "github_graphql_url", "github_endpoint")),
            ):
                for alias in aliases:
                    url = str(overrides.get(alias) or "").strip()
                    if url:
                        overrides[key] = url
                        break
                else:
                    overrides.pop(key, None)
            # A variable name, never a token; an empty cell is ignored.
            from harbor.github_token import validate_token_env
            token_env = validate_token_env(overrides.get("github_token_env"),
                                           where=f"Harbor project {definition.name} github_token_env")
            if token_env:
                overrides["github_token_env"] = token_env
            else:
                overrides.pop("github_token_env", None)
            registry_github_keys = _resolve_registry_github(definition.name, overrides)
            _parse_registry_values(definition.name, overrides)
            overrides["repo_path"] = definition.repo_path
            overrides = {
                key: value
                for key, value in overrides.items()
                if key
                in {
                    "linear_project_slug",
                    "linear_projects",
                    "linear_team",
                    "linear_api_url",
                    "github_api_url",
                    "github_token_env",
                    "poll_interval_seconds",
                    "heartbeat_seconds",
                    "poll_states",
                    "dispatch_states",
                    "hold_all",
                    "builder_provider",
                    "firstmate_provider",
                    "builder_model",
                    "builder_fallback_models",
                    "firstmate_fallback_models",
                    "builder_effort",
                    "firstmate_model",
                    "firstmate_effort",
                    "skill",
                    "workflow_path",
                    "playwright_browser_image",
                    "deadline_minutes",
                    "base_branch",
                    "worktree_root",
                    "github_repository",
                    "required_checks",
                    "bot_rework_cap",
                    "hold",
                    "repo_path",
                    "install_command",
                }
            }
            if pipeline is None or not pipeline.is_file():
                expected = pipeline or (definition.repo_path / ".harbor" / "pipeline.md")
                raise ValueError(
                    f"Harbor project {definition.name} is missing its live pipeline: expected {expected}; "
                    "refusing to fall back to AGENTS.md"
                )
            resolved = replace(
                ProjectConfig.from_pipeline(definition.name, pipeline, **overrides),
                registry_path=registry_path,
                registry_github_keys=registry_github_keys,
            )
            # Fail closed here, before any command runs, on a pipeline
            # github_token_env that is not a variable name (or is a token).
            from harbor.config.profile import PipelineProfile
            try:
                PipelineProfile.from_project(resolved)
            except ValueError as exc:
                raise ValueError(f"Harbor project {definition.name}: {exc}") from None
            return resolved

    if registry_loaded:
        raise ValueError(f"unknown Harbor project: {name}")

    if not registry_loaded:
        expected = Path(configured).expanduser() if configured else base / "projects.md"
        raise ValueError(
            f"no Harbor project registry found; create {expected} or set HARBOR_PROJECTS_FILE"
        )


__all__ = [
    "DISPATCH_STATES",
    "POLL_STATES",
    "ProjectConfig",
    "get_project",
    "load_project",
    "parse_pipeline_markdown",
]

load_project = get_project

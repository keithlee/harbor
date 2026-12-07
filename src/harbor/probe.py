"""``harbor doctor PROJECT --probe``: launch the real builder once and check its environment.

A sandbox or permission problem otherwise shows up mid-ticket, as a blocked
builder and an escalation. The probe finds it before any ticket is dispatched:
it builds the builder exactly as a dispatch does (the production runner
factory, so the same provider, model, sandbox, permissions, environment and
launch argv), runs it once in a throwaway worktree, and asks it to run a fixed
check script. Each check that fails names the config key or OS permission that
fixes it.

The probe never writes to GitHub or Linear: the script's GitHub check is a
``GET`` through the builder's own helper, and nothing here talks to Linear.
The throwaway worktree and its branch are removed afterwards, whether the probe
passes, fails or crashes. The run is recorded in a throwaway ledger, so the
project's ledger gets no run row for it.

``harbor start`` runs the probe only when ``[builder] probe_on_start = true``
(off by default: it is a real, paid builder turn). A pass is cached by config
digest and Harbor version (see :func:`config_digest`), so a restart with
nothing changed does not run it again.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

PROBE_PREFIX = "HARBOR-PROBE-"
PROBE_DIR = ".harbor-probe"
PROBE_DEADLINE_SECONDS = 15 * 60
RESULT_MARKER = "HARBOR-PROBE\t"
CACHE_FILE = "probe-cache.json"


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""
    fix: str = ""

    def line(self) -> str:
        if self.ok:
            return f"Probe {self.name}: ok" + (f" ({self.detail})" if self.detail else "")
        return f"Probe {self.name}: FAILED ({self.detail}); fix: {self.fix}"


@dataclass
class ProbeReport:
    provider: str
    checks: list[Check] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(check.ok for check in self.checks)

    def lines(self) -> list[str]:
        verdict = "passed" if self.passed else "FAILED"
        return [*(check.line() for check in self.checks), f"Probe: {verdict} ({self.provider} builder)"]


def fix_for(name: str, provider: str) -> str:
    """The config key or OS permission that fixes a failed check."""

    executable = f"HARBOR_{provider.upper()}_EXECUTABLE"
    if name == "launch":
        login = "claude auth login" if provider == "claude" else "codex login"
        return (f"builder_provider ({provider}) must run: put its CLI on PATH or set {executable}, sign it in "
                f"(`{login}`), and check the controller model in .harbor/workflow/config.toml")
    if name == "script":
        return ("the builder did not run the probe script with Bash; with [builder] permission_mode = \"dontAsk\" "
                "set [builder] sandbox = true (dontAsk refuses unsandboxed Bash), or use permission_mode = \"auto\"")
    if name == "harbor":
        return ("the builder's PATH must run Harbor's shim: a shell startup file (~/.zshrc, ~/.bashrc, ~/.profile) "
                "replaces or reorders PATH, so prepend to PATH there instead; the registry (HARBOR_PROJECTS_FILE) "
                "must still exist; see the `Builder harbor` line of `harbor doctor`")
    if name == "github":
        return ("github_token_env (export the variable it names, with read access to github_repository) and "
                "github_api_url; with [builder] sandbox = true the API host must be reachable from the sandbox")
    if name == "edit":
        if provider == "claude":
            return ("worktree_root must be writable by the builder: the Edit/Write tools are allowed only in the "
                    "ticket worktree, and with [builder] sandbox = true Bash writes only there; on macOS grant your "
                    "terminal Full Disk Access when worktree_root is under a protected folder")
        return ("worktree_root must be writable by the builder: Codex's workspace-write sandbox writes only the "
                "worktree; on macOS grant your terminal Full Disk Access when worktree_root is under a protected folder")
    if name == "install":
        return "install_command (registry or pipeline): its executable is not on the builder's PATH"
    if name.startswith("check:"):
        return (f"[checks.{name.split(':', 1)[1]}] command in .harbor/workflow/workflow.toml: its executable is not "
                "on the builder's PATH")
    if name.startswith("domain:"):
        return (f"[builder] allowed_domains lists {name.split(':', 1)[1]}: check DNS, proxy and firewall; with "
                "[builder] sandbox = true only listed hosts are reachable")
    if name == "device:android":
        return ("[builder] device_proof android: start an emulator or attach a device so `adb devices` lists it "
                "(adb must be on PATH)")
    if name == "device:ios":
        return ("[builder] device_proof ios: boot an iOS Simulator (macOS with Xcode only); with [builder] sandbox = "
                "true the sandbox needs the CoreSimulator Mach services device_proof grants")
    if name == "device:web":
        return ("[builder] device_proof web: the builder must bind a local port (macOS sandbox network.allowLocalBinding, "
                "granted by device_proof web; python3 must be on PATH)")
    return "see docs/configurable-workflows.md#builder-probe"


# ---------------------------------------------------------------------------
# The script the builder runs
# ---------------------------------------------------------------------------

def _first_word(command: Any) -> str:
    if isinstance(command, str):
        parts = shlex.split(command)
    else:
        parts = [str(item) for item in command or ()]
    return parts[0] if parts else ""


def probe_script(*, project: str, edit_token: str, helper: str, repository: str,
                 install: str, checks: dict[str, str], domains: tuple[str, ...],
                 devices: tuple[str, ...]) -> str:
    """A POSIX ``sh`` script: one ``HARBOR-PROBE<TAB>name<TAB>ok|fail<TAB>detail`` line per check.

    It writes the lines to ``.harbor-probe/result.tsv`` and to stdout (Harbor
    reads the file, or the builder's summary when the file could not be
    written). Every command in it reads; none writes outside the worktree.
    """

    q = shlex.quote
    lines = [
        "#!/bin/sh",
        "# Written by harbor doctor --probe. Read-only checks of the builder's environment.",
        'cd "$(dirname "$0")/.." || exit 1',
        f"result={PROBE_DIR}/result.tsv",
        'one() { printf "%s" "$1" | tr "\\n\\t\\r" "   " | cut -c1-300; }',
        'emit() { line=$(printf "HARBOR-PROBE\\t%s\\t%s\\t%s" "$1" "$2" "$(one "$3")"); '
        'printf "%s\\n" "$line"; ( printf "%s\\n" "$line" >> "$result.tmp" ) 2>/dev/null; }',
        # Writes run in a subshell: a failed redirection must not end the script.
        '( : > "$result.tmp" ) 2>/dev/null',
        # (a) harbor runs, with this project's registry and ledger.
        'found=$(command -v harbor 2>/dev/null)',
        'if [ -z "$found" ]; then emit harbor fail "harbor is not on the builder PATH";',
        f'elif out=$(harbor status {q(project)} --json 2>&1 >/dev/null); then emit harbor ok "$found";',
        'else emit harbor fail "harbor status exited non-zero: $out"; fi',
    ]
    # (b) the GitHub helper can read (GET only).
    if helper and repository:
        lines += [
            f"if out=$({helper} api GET {q('/repos/' + repository)} 2>&1 >/dev/null); "
            f"then emit github ok {q('read ' + repository)};",
            'else emit github fail "$out"; fi',
        ]
    else:
        lines.append('emit github ok "skipped: no github_repository is configured"')
    # (c) a file edit in the worktree: the builder's own file tool, then Bash.
    lines += [
        f'if [ "$(cat {PROBE_DIR}/edit.txt 2>/dev/null)" != {q(edit_token)} ]; then '
        f'emit edit fail "the builder\'s file tool did not write {PROBE_DIR}/edit.txt";',
        f'elif ! ( printf ok > {PROBE_DIR}/shell-write ) 2>/dev/null; then emit edit fail "Bash cannot write in the worktree";',
        'else emit edit ok "file tool and Bash wrote the worktree"; fi',
    ]
    # (d) the install and test commands start (their executables resolve).
    commands = ([("install", install)] if install else []) + [(f"check:{name}", word) for name, word in checks.items()]
    for name, word in commands:
        lines.append(f"if command -v {q(word)} >/dev/null 2>&1; then emit {q(name)} ok {q(word)}; "
                     f"else emit {q(name)} fail {q(word + ' not found on PATH')}; fi")
    # (e) each allowed domain and device is reachable.
    for domain in domains:
        name = f"domain:{domain}"
        lines += [
            f'if ! command -v curl >/dev/null 2>&1; then emit {q(name)} fail "curl not found on PATH";',
            f"elif out=$(curl -sS -o /dev/null --max-time 10 {q('https://' + domain + '/')} 2>&1); "
            f"then emit {q(name)} ok reachable;",
            f'else emit {q(name)} fail "$out"; fi',
        ]
    for device in devices:
        name = f"device:{device}"
        if device == "android":
            test = "adb devices 2>&1 | grep -q '[[:space:]]device$'"
            missing = "adb lists no attached device"
        elif device == "ios":
            test = "xcrun simctl list devices booted 2>&1 | grep -q Booted"
            missing = "no booted iOS Simulator is visible"
        else:
            test = ("python3 -c 'import socket; s = socket.socket(); s.bind((\"127.0.0.1\", 0)); s.listen()' "
                    ">/dev/null 2>&1")
            missing = "cannot bind a local port"
        lines.append(f"if {test}; then emit {q(name)} ok available; else emit {q(name)} fail {q(missing)}; fi")
    lines += ['( mv "$result.tmp" "$result" ) 2>/dev/null', "exit 0", ""]
    return "\n".join(lines)


def probe_instruction(edit_token: str) -> str:
    return (
        "This is a Harbor environment probe, not a ticket. Do only these three steps, then finish.\n"
        f"1. With your file-editing tool (Claude Code: Write; Codex: apply_patch), create the file "
        f"`{PROBE_DIR}/edit.txt` in your working directory containing exactly `{edit_token}` (no newline needed).\n"
        f"2. Run this one shell command from your working directory: `sh {PROBE_DIR}/probe.sh`\n"
        "3. Finish with status \"completed\", outcome \"no_pr\", waiting_on \"none\", no PR, no blocker, and put "
        "the command's complete output, unchanged, in `summary`.\n"
        "Do not run any other command, change any other file, commit, push, or contact GitHub or Linear. "
        "If a step is refused, still finish as above and say which step was refused in `summary`.\n"
        f"HARBOR-PROBE-EDIT path={PROBE_DIR}/edit.txt content={edit_token}"
    )


def parse_results(text: str) -> dict[str, tuple[bool, str]]:
    results: dict[str, tuple[bool, str]] = {}
    for line in text.splitlines():
        start = line.find(RESULT_MARKER)
        if start < 0:
            continue
        parts = line[start + len(RESULT_MARKER):].split("\t", 2)
        if len(parts) >= 2 and parts[1] in ("ok", "fail"):
            results[parts[0]] = (parts[1] == "ok", parts[2].strip() if len(parts) > 2 else "")
    return results


# ---------------------------------------------------------------------------
# Running it
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=120,
                          stdin=subprocess.DEVNULL)


def discard_worktree(repo: Path, root: Path, path: Path, branch: str) -> None:
    """Remove the probe's own worktree and branch, whatever the builder left in it.

    Only a directory directly under the worktree root whose name carries the
    probe prefix is touched, so this can never remove a ticket's worktree.
    """

    root, target = Path(root).resolve(), Path(path)
    if target.parent.resolve() != root or not target.name.startswith(PROBE_PREFIX) or target.is_symlink():
        raise ValueError(f"refusing to discard {target}: not a probe worktree under {root}")
    if target.exists():
        # A builder (or a failed check) may leave directories read-only; removal needs them writable.
        for directory, _, _ in os.walk(target):
            with contextlib.suppress(OSError):
                os.chmod(directory, os.stat(directory).st_mode | stat.S_IWUSR | stat.S_IXUSR)
        _git(repo, "worktree", "remove", "--force", str(target))
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
    _git(repo, "worktree", "prune")
    if branch.startswith("harbor/" + PROBE_PREFIX):
        _git(repo, "branch", "-D", branch)


def _commands(config: Any, workflow: Any) -> tuple[str, dict[str, str]]:
    from harbor.worktree import _install_command
    install = _install_command(getattr(config, "install_command", None))
    checks = {name: _first_word(spec.get("command")) for name, spec in (workflow.config.get("checks") or {}).items()}
    return (install[0] if install else ""), {name: word for name, word in checks.items() if word}


async def run_probe(config: Any, *, before_launch: Callable[[Any], None] | None = None) -> ProbeReport:
    """Launch the configured builder once in a throwaway worktree and check its environment.

    ``before_launch`` (a test seam) is called with the runner just before it starts.
    """

    from harbor.cli import (
        _disk_floor_gb, _pipeline_setting, _worktree_root, build_production_dispatcher, builder_github,
    )
    from harbor.config.workflow import builder_allowed_domains, load_workflow
    from harbor.db import HarborDB
    from harbor.worktree import WorktreeManager

    provider = getattr(config, "builder_provider", "codex")
    report = ProbeReport(provider)
    workflow = load_workflow(Path(config.workflow_path))
    install, checks = _commands(config, workflow)
    if install and not shutil.which(install):
        # Harbor runs install_command itself when it creates a ticket worktree.
        report.checks.append(Check("install", False, f"{install} not found on Harbor's PATH", fix_for("install", provider)))
    root = _worktree_root(config)
    manager = WorktreeManager(
        config.repo_path, root=root, repo_name=config.name,
        base_branch=_pipeline_setting(config, "base_branch", "main"),
        remote=_pipeline_setting(config, "git_remote", "origin"),
        install_command="", disk_floor_gb=_disk_floor_gb(config),
    )
    ticket = PROBE_PREFIX + uuid.uuid4().hex[:8]
    branch = f"harbor/{ticket}"
    with tempfile.TemporaryDirectory(prefix="harbor-probe-") as scratch:
        db = HarborDB(Path(scratch) / "probe.db")
        target = manager.path_for(ticket)
        try:
            try:
                _, _, factory = build_production_dispatcher(config, db, worktree_manager=manager)
            except ValueError as exc:
                report.checks.append(Check("launch", False, str(exc), fix_for("launch", provider)))
                return report
            worktree = manager.create(ticket)
            path = Path(getattr(worktree, "path", worktree))
            runner = factory(worktree, SimpleNamespace(ticket={"identifier": ticket}, run_id=None, action="dispatch"))
            runner.deadline_seconds = min(float(runner.deadline_seconds), PROBE_DEADLINE_SECONDS)
            github = builder_github(config, workflow, provider)
            token = uuid.uuid4().hex
            domains = builder_allowed_domains(workflow.config)
            # The platforms the factory granted this runner (device proof is Claude-only).
            devices = tuple(getattr(runner, "device_proof", ()) or ())
            (path / PROBE_DIR).mkdir()
            script = probe_script(
                project=config.name, edit_token=token, helper=github["helper"], repository=github["repository"],
                install=install, checks=checks, domains=domains, devices=devices,
            )
            (path / PROBE_DIR / "probe.sh").write_text(script, encoding="utf-8")
            if before_launch is not None:
                before_launch(runner)
            result = await runner.start(probe_instruction(token))
            report.checks.extend(_checks(path, result, provider, install, checks, domains, devices))
            return report
        finally:
            try:
                discard_worktree(manager.repo, root, target, branch)
            finally:
                db.close()


def _checks(path: Path, result: Any, provider: str, install: str, checks: dict[str, str],
            domains: tuple[str, ...], devices: tuple[str, ...]) -> list[Check]:
    status = str(getattr(result, "status", "") or "")
    if status not in ("completed", "waiting", "blocked"):
        detail = str(getattr(result, "error", None) or getattr(result, "summary", "") or status or "no result")
        return [Check("launch", False, detail, fix_for("launch", provider))]
    try:
        text = (path / PROBE_DIR / "result.tsv").read_text(encoding="utf-8")
    except OSError:
        text = ""
    found = parse_results(text) or parse_results(str(getattr(result, "summary", "") or ""))
    if not found:
        return [Check("launch", True, f"{provider} builder ran"),
                Check("script", False, "no probe result came back", fix_for("script", provider))]
    expected = ["harbor", "github", "edit", *(["install"] if install else []), *(f"check:{name}" for name in checks),
                *(f"domain:{domain}" for domain in domains), *(f"device:{device}" for device in devices)]
    items = [Check("launch", True, f"{provider} builder ran")]
    for name in expected:
        ok, detail = found.get(name, (False, "not reported by the probe script"))
        items.append(Check(name, ok, detail, "" if ok else fix_for(name, provider)))
    return items


# ---------------------------------------------------------------------------
# The start-up cache
# ---------------------------------------------------------------------------

def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in sorted(value.items(), key=lambda item: str(item[0]))}
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(item) for item in value)
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def config_digest(config: Any, workflow: Any) -> str:
    """What the probe result depends on: the project config, the workflow package and the builder executable."""

    provider = getattr(config, "builder_provider", "codex")
    executable = os.environ.get(f"HARBOR_{provider.upper()}_EXECUTABLE", provider)
    data = {
        "project": _plain(config),
        "workflow": workflow.digest,
        "executable": shutil.which(executable) or executable,
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def harbor_version() -> str:
    import harbor
    return str(getattr(harbor, "__version__", ""))


def cache_path(db_path: Path) -> Path:
    return Path(db_path).expanduser().resolve().parent / CACHE_FILE


def cached_pass(db_path: Path, project: str, digest: str) -> bool:
    try:
        entry = json.loads(cache_path(db_path).read_text(encoding="utf-8")).get(project) or {}
    except (OSError, ValueError, AttributeError):
        return False
    return entry.get("digest") == digest and entry.get("version") == harbor_version()


def record_pass(db_path: Path, project: str, digest: str) -> None:
    path = cache_path(db_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[project] = {"digest": digest, "version": harbor_version()}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def forget(db_path: Path, project: str) -> None:
    path = cache_path(db_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if isinstance(data, dict) and data.pop(project, None) is not None:
        path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


async def probe_and_record(config: Any, workflow: Any, db_path: Path, *,
                           out: Callable[[str], None] = print) -> bool:
    """Run the probe, print its lines, and cache a pass (a failure clears the cache)."""

    digest = config_digest(config, workflow)
    try:
        report = await run_probe(config)
    except Exception as exc:  # the worktree is already gone; report, never trace back
        out(f"Probe: FAILED (the probe crashed: {type(exc).__name__}: {exc})")
        forget(db_path, config.name)
        return False
    for line in report.lines():
        out(line)
    if report.passed:
        record_pass(db_path, config.name, digest)
    else:
        forget(db_path, config.name)
    return report.passed


async def startup_gate(config: Any, workflow: Any, db_path: Path, *,
                       out: Callable[[str], None] = print) -> None:
    """``harbor start``: with ``[builder] probe_on_start = true``, refuse to dispatch unless the probe passes.

    Raises ``ValueError`` (start's configuration-error path) on a failure.
    """

    from harbor.config.workflow import builder_probe_on_start
    if not builder_probe_on_start(workflow.config):
        return
    digest = config_digest(config, workflow)
    if cached_pass(db_path, config.name, digest):
        out(f"Harbor: builder probe: passed earlier for this config and Harbor {harbor_version()} (cached)")
        return
    out(f"Harbor: builder probe: launching a {getattr(config, 'builder_provider', 'codex')} builder "
        "in a throwaway worktree ([builder] probe_on_start = true)")
    if not await probe_and_record(config, workflow, db_path, out=out):
        raise ValueError(
            "the builder probe failed, so no ticket is dispatched; fix the checks above and run "
            f"`harbor doctor {config.name} --probe`, or set [builder] probe_on_start = false"
        )


__all__ = [
    "Check", "ProbeReport", "cached_pass", "config_digest", "fix_for", "probe_and_record", "record_pass",
    "run_probe", "startup_gate",
]

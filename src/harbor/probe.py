"""``harbor doctor PROJECT --probe``: launch the real builder once and check its environment.

The builder comes from the production runner factory (same provider, sandbox,
permissions, environment and argv as a dispatch) and runs a fixed, read-only
check script in a throwaway worktree, which is removed on pass, fail or crash.
Each failed check names the setting that fixes it. ``harbor start`` runs it only
with ``[builder] probe_on_start = true``; a pass is cached (see ``config_digest``).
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
import sys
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
# How long an install or test command must stay up to count as started; then its process group is stopped.
START_WINDOW_SECONDS = 3.0
# The most any other command in the probe script may take (adb, simctl, harbor, the helper, curl).
CHECK_TIMEOUT_SECONDS = 20.0
LAUNCH_FAILURES = (126, 127)  # the shell's "not executable" and "not found"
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
        return ("install_command (registry or pipeline): its executable must be on Harbor's and the builder's PATH "
                "and start")
    if name == "worktree":
        return "worktree_root, git_remote, base_branch and disk_floor_gb"
    if name.startswith("check:"):
        return (f"[checks.{name.split(':', 1)[1]}] command in .harbor/workflow/workflow.toml: its executable must be "
                "on the builder's PATH and start")
    if name.startswith("domain:"):
        return (f"[builder] allowed_domains lists {name.split(':', 1)[1]}: check DNS, proxy and firewall; with "
                "[builder] sandbox = true only listed hosts are reachable")
    if name == "device:android":
        return ("[builder] device_proof android: start an emulator or attach a device so `adb devices` lists it "
                "(adb must be on PATH); with [builder] sandbox = true, adb needs the local-port grant device_proof adds")
    if name == "device:ios":
        return ("[builder] device_proof ios: boot an iOS Simulator (macOS with Xcode only); with [builder] sandbox = "
                "true the sandbox needs the CoreSimulator Mach services device_proof grants")
    if name == "device:web":
        return ("[builder] device_proof web: the builder must bind a local port (macOS sandbox network.allowLocalBinding, "
                "granted by device_proof web; python3 must be on PATH)")
    return "see docs/configurable-workflows.md#builder-probe"


# (text, check, fix) for the set-up errors Harbor raises before the builder can launch, matched by message.
SETUP_FAILURES: tuple[tuple[str, str, str], ...] = (
    ("no GitHub token", "github",
     "github_token_env: export the variable it names (without github_token_env, GITHUB_TOKEN or GH_TOKEN), "
     "with read access to github_repository; or remove github_repository"),
    *((text, "github", "github_token_env must name an environment variable, such as SAMPLE_GITHUB_TOKEN")
      for text in ("github_token_env", "HARBOR_GITHUB_TOKEN_ENV")),
    ('github.transport = "mcp" requires', "github",
     '[github] transport = "rest" in .harbor/workflow/workflow.toml, or builder_provider: claude'),
    ("github.mcp_url", "github", "[github] mcp_url in .harbor/workflow/workflow.toml (required for GitHub Enterprise Server)"),
    ("GitHub API URL", "github", "github_api_url must be an https URL with a plain host name"),
    ('linear.transport = "mcp" requires', "linear",
     '[linear] transport = "cli" in .harbor/workflow/workflow.toml, or builder_provider: claude'),
    ("linear.mcp_url", "linear",
     "[linear] mcp_url in .harbor/workflow/workflow.toml (required when linear_api_url is not Linear's hosted API)"),
    ("install_command", "install",
     "install_command in the registry or .harbor/pipeline.md: set it explicitly (`none` for no installation)"),
    ("project registry", "harbor", "HARBOR_PROJECTS_FILE must name the project registry file"),
    ("harbor shim", "harbor",
     "XDG_STATE_HOME: an absolute directory Harbor can write, outside the ledger directory, worktree_root, the "
     "repository and system temporary directories"),
    ("project-native browser", "launch", "playwright_browser_image: remove it for a Claude builder"),
    ("HARBOR_CLAUDE_ATTRIBUTION", "launch", "HARBOR_CLAUDE_ATTRIBUTION must be off, on or unset"),
    ("Claude Code model", "launch", "[controller] model in .harbor/workflow/config.toml must be a Claude model"),
    ("Claude Code reasoning effort", "launch", "[controller] reasoning_effort in .harbor/workflow/config.toml"),
)


def setup_failure(message: str, provider: str) -> tuple[str, str]:
    """The check and fix for an error Harbor raised while building the builder."""

    for text, name, fix in SETUP_FAILURES:
        if text in message:
            return name, fix
    return "launch", fix_for("launch", provider)


def worktree_failure(exc: BaseException) -> str:
    """The fix for a throwaway worktree Harbor could not create (what a ticket's dispatch would hit too)."""

    from harbor.worktree import DiskFloor, WorktreeConfinementError
    message = str(exc)
    if isinstance(exc, DiskFloor):
        return "disk_floor_gb: free space on the volume holding worktree_root, or lower disk_floor_gb"
    if isinstance(exc, WorktreeConfinementError):
        return "worktree_root must be a real directory (not a symlink) that holds Harbor's worktrees"
    if "git fetch" in message:
        return "git_remote (default origin) must be reachable from Harbor, and base_branch must exist on it"
    if "git worktree add" in message:
        return "base_branch must exist on git_remote, and worktree_root must be writable"
    if "git executable" in message:
        return "git must be on Harbor's PATH"
    return "worktree_root must be a directory Harbor can create and write"


# ---------------------------------------------------------------------------
# The script the builder runs
# ---------------------------------------------------------------------------

def _argv(command: Any) -> tuple[str, ...]:
    if isinstance(command, str):
        return tuple(shlex.split(command))
    return tuple(str(item) for item in command or ())


def _bounded(argv: list[str], seconds: float, *, cwd: str | None = None, quiet: bool = True,
             always_stop: bool = True) -> tuple[int | None, str]:
    """Run ``argv`` in its own process group for at most ``seconds`` (standard library only).

    Returns (exit code, None if still running at the deadline; launch error or ""). At the deadline, and
    after it exits with ``always_stop``, the whole group gets SIGTERM then SIGKILL, so nothing outlives it.
    """

    import signal
    import time
    out = subprocess.DEVNULL if quiet else None
    try:
        process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                                   start_new_session=True)
    except FileNotFoundError:
        return 127, f"{argv[0]} not found on PATH"
    except PermissionError:
        return 126, f"{argv[0]} is not executable"
    except OSError as exc:
        return 126, f"{argv[0]} could not start ({exc.strerror or exc})"
    try:
        code = process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        code = None
    if code is None or always_stop:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, sig)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    os.killpg(process.pid, 0)
                except (ProcessLookupError, PermissionError):
                    break
                with contextlib.suppress(ChildProcessError):
                    process.poll()
                time.sleep(0.05)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=2.0)
    return code, ""


def start_command(argv: list[str], *, window: float = START_WINDOW_SECONDS, cwd: str | None = None) -> tuple[bool, str]:
    """Start ``argv`` and say whether it launched: it did unless it failed to (not found, not
    executable, exit 126/127) within ``window`` seconds. It is then stopped, with its whole group."""

    if not argv:
        return False, "empty command"
    code, error = _bounded(argv, window, cwd=cwd)
    if error:
        return False, error
    if code is None:
        return True, f"{argv[0]} started (running after {window:g}s; stopped)"
    if code in LAUNCH_FAILURES:
        return False, f"{argv[0]} exited {code} at launch (not found or not executable)"
    return True, f"{argv[0]} started (exited {code} within {window:g}s)"


def _main(args: list[str]) -> int:
    """``--start|--run SECONDS -- ARGV``: print whether ARGV started; or run it, exit 124 on timeout."""

    if len(args) < 3 or args[0] not in ("--start", "--run") or args[2] != "--":
        print("usage: probe.py --start|--run SECONDS -- ARGV...", file=sys.stderr)
        return 2
    seconds, argv = float(args[1]), args[3:]
    if args[0] == "--start":
        ok, detail = start_command(argv, window=seconds, cwd=os.getcwd())
        print(detail)
        return 0 if ok else 1
    code, error = _bounded(argv, seconds, quiet=False, always_stop=False) if argv else (2, "empty command")
    if error or code is None:
        print(error or f"{argv[0]} timed out after {seconds:g}s", file=sys.stderr)
    return 124 if code is None else code


def probe_script(*, project: str, edit_token: str, helper: str, repository: str,
                 install: tuple[str, ...], checks: dict[str, tuple[str, ...]], domains: tuple[str, ...],
                 devices: tuple[str, ...], python: str | None = None,
                 window: float = START_WINDOW_SECONDS, timeout: float = CHECK_TIMEOUT_SECONDS) -> str:
    """A read-only POSIX ``sh`` script printing, and writing to ``result.tsv``, one
    ``HARBOR-PROBE<TAB>name<TAB>ok|fail<TAB>detail`` line per check. A command that could hang runs
    through ``bounded`` (``_main --run``), so it fails its own check after ``timeout`` seconds."""

    q = shlex.quote
    me = f"{q(python or sys.executable)} -I {q(str(Path(__file__).resolve()))}"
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
        f'bounded() {{ {me} --run {timeout:g} -- "$@"; }}',
        # (a) harbor runs, with this project's registry and ledger.
        'found=$(command -v harbor 2>/dev/null)',
        'if [ -z "$found" ]; then emit harbor fail "harbor is not on the builder PATH";',
        f'elif out=$(bounded harbor status {q(project)} --json 2>&1 >/dev/null); then emit harbor ok "$found";',
        'else emit harbor fail "harbor status exited non-zero: $out"; fi',
    ]
    # (b) the GitHub helper can read (GET only).
    if helper and repository:
        lines += [
            f"if out=$(bounded {helper} api GET {q('/repos/' + repository)} 2>&1 >/dev/null); "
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
    # (d) the install and test commands start: each is launched in this throwaway
    # worktree and stopped (its whole process group) after a short window.
    starter = f"{me} --start {window:g} --"
    commands = ([("install", install)] if install else []) + [(f"check:{name}", argv) for name, argv in checks.items()]
    for name, argv in commands:
        lines.append(f"if out=$({starter} {' '.join(q(item) for item in argv)} 2>&1); "
                     f'then emit {q(name)} ok "$out"; else emit {q(name)} fail "$out"; fi')
    # (e) each allowed domain and device is reachable.
    for domain in domains:
        name = f"domain:{domain}"
        lines += [
            f'if ! command -v curl >/dev/null 2>&1; then emit {q(name)} fail "curl not found on PATH";',
            f"elif out=$(bounded curl -sS -o /dev/null --max-time 10 {q('https://' + domain + '/')} 2>&1); "
            f"then emit {q(name)} ok reachable;",
            f'else emit {q(name)} fail "$out"; fi',
        ]
    for device in devices:
        name = f"device:{device}"
        if device == "android":
            run, pattern, missing = "adb devices", "[[:space:]]device$", "adb lists no attached device"
        elif device == "ios":
            run, pattern, missing = "xcrun simctl list devices booted", "Booted", "no booted iOS Simulator is visible"
        else:
            run = ("python3 -c 'import socket; s = socket.socket(); s.bind((\"127.0.0.1\", 0)); s.listen(); "
                   "print(\"bound\")'")
            pattern, missing = "^bound$", "cannot bind a local port"
        lines.append(f"out=$(bounded {run} 2>&1); if printf '%s\\n' \"$out\" | grep -q {q(pattern)}; "
                     f'then emit {q(name)} ok available; else emit {q(name)} fail {q(missing + ": ")}"$out"; fi')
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
    """Remove the probe's worktree and branch, whatever is in it; only a probe directory under ``root``."""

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


def _commands(config: Any, workflow: Any) -> tuple[tuple[str, ...], dict[str, tuple[str, ...]]]:
    from harbor.worktree import _install_command
    # Unset, dispatch refuses before any default install runs (a set-up failure names install_command).
    configured = getattr(config, "install_command", None)
    install = _install_command(configured) if configured is not None else ()
    checks = {name: _argv(spec.get("command")) for name, spec in (workflow.config.get("checks") or {}).items()}
    return tuple(install), {name: argv for name, argv in checks.items() if argv}


async def run_probe(config: Any, *, before_launch: Callable[[Any], None] | None = None) -> ProbeReport:
    """Launch the configured builder once in a throwaway worktree; ``before_launch`` is a test seam."""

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
    if install and not shutil.which(install[0]):
        # Harbor runs install_command itself when it creates a ticket worktree.
        report.checks.append(Check("install", False, f"{install[0]} not found on Harbor's PATH",
                                   fix_for("install", provider)))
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
                name, fix = setup_failure(str(exc), provider)
                report.checks.append(Check(name, False, str(exc), fix))
                return report
            from harbor.worktree import WorktreeError
            try:
                worktree = manager.create(ticket)
            except (WorktreeError, OSError) as exc:
                report.checks.append(Check("worktree", False, str(exc), worktree_failure(exc)))
                return report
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
                install=install, checks=checks, domains=domains, devices=devices, timeout=CHECK_TIMEOUT_SECONDS,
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


def _checks(path: Path, result: Any, provider: str, install: tuple[str, ...], checks: dict[str, tuple[str, ...]],
            domains: tuple[str, ...], devices: tuple[str, ...]) -> list[Check]:
    status = str(getattr(result, "status", "") or "")
    finished = status in ("completed", "waiting", "blocked")
    ended = str(getattr(result, "error", None) or getattr(result, "summary", "") or status or "no result")
    # A turn that ended early (deadline, crash) may still have left partial results in result.tsv.tmp.
    text = ""
    for name in ("result.tsv", "result.tsv.tmp"):
        with contextlib.suppress(OSError):
            text = text or (path / PROBE_DIR / name).read_text(encoding="utf-8")
    found = parse_results(text) or parse_results(str(getattr(result, "summary", "") or ""))
    if not finished and not found:
        return [Check("launch", False, ended, fix_for("launch", provider))]
    if not found:
        return [Check("launch", True, f"{provider} builder ran"),
                Check("script", False, "no probe result came back", fix_for("script", provider))]
    expected = ["harbor", "github", "edit", *(["install"] if install else []), *(f"check:{name}" for name in checks),
                *(f"domain:{domain}" for domain in domains), *(f"device:{device}" for device in devices)]
    items = [Check("launch", finished, f"{provider} builder ran" if finished else f"{provider} builder ran the "
                   f"script, but its turn did not return a schema-valid result ({ended})",
                   "" if finished else fix_for("launch", provider))]
    first = True
    for name in expected:
        missing = "not reported by the probe script"
        if not finished:
            missing = (f"no result: the builder's turn ended ({ended}) while this check ran" if first
                       else "not reached")
        if name not in found:
            first = False
        ok, detail = found.get(name, (False, missing))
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


def _resolved(compute: Callable[[], Any]) -> Any:
    """A resolved setting for the digest; a configuration error is part of the state too."""

    try:
        return _plain(compute())
    except (ValueError, OSError) as exc:
        return {"error": str(exc)}


def _file_digest(path: Any) -> str:
    try:
        return hashlib.sha256(Path(path).expanduser().read_bytes()).hexdigest() if path else ""
    except OSError:
        return ""


def config_digest(config: Any, workflow: Any) -> str:
    """Every resolved setting the probe launches or checks with (names and URLs, never a token value).

    The pipeline file is hashed too: ``PipelineProfile`` reads GitHub settings from it, not from the config.
    """

    from harbor.cli import _builder_environment, _pipeline_setting, builder_github
    from harbor.config.profile import PipelineProfile
    from harbor.runner.claude import ATTRIBUTION_ENV

    provider = getattr(config, "builder_provider", "codex")
    executable = os.environ.get(f"HARBOR_{provider.upper()}_EXECUTABLE", provider)

    def github() -> dict[str, Any]:
        resolved = dict(builder_github(config, workflow, provider))
        resolved.pop("fact", None)  # prose built from the fields kept here
        return resolved

    def environment() -> dict[str, Any]:
        builder = _builder_environment(config)
        # Paths and variable names only: ``tokens`` holds values and stays out.
        return {"registry": str(builder.registry), "ledger": str(builder.db_path), "shim": str(builder.bin_dir),
                "token_env": builder.token_env, "configured_token_env": builder.configured_token_env}

    data = {
        "project": _plain(config),
        "pipeline_file": _file_digest(getattr(config, "pipeline_path", None)),
        "profile": _resolved(lambda: PipelineProfile.from_project(config)),
        "github": _resolved(github),
        "builder_environment": _resolved(environment),
        "base_branch": _pipeline_setting(config, "base_branch", "main"),
        "git_remote": _pipeline_setting(config, "git_remote", "origin"),
        "attribution": os.environ.get(ATTRIBUTION_ENV, ""),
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
    """With ``[builder] probe_on_start = true``, raise ``ValueError`` (start refuses) unless the probe passes."""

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


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))

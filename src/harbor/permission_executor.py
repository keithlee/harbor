"""Harbor runs a builder's permission-blocked commands itself: no model, no shell.

Each command was checked by :mod:`harbor.operator_guard` when the blocker
arrived. Here Harbor checks it again, then runs it with ``subprocess``: an
argv list, ``shell=False``, one command at a time, from the requested
directory inside the ticket worktree, with a minimal environment and a timeout
per command. Exit codes and output are what the processes returned, truncated
and redacted before Harbor stores them or hands them to the builder.

* Paths are re-checked immediately before each command (no symlink anywhere
  below the worktree root, no ``.git``), and Harbor opens a ``> FILE`` target
  itself with ``O_NOFOLLOW``.
* git runs only through :mod:`harbor.safe_git`'s hardening: the worktree's git
  directories are verified and pinned (``GIT_DIR``, ``GIT_COMMON_DIR``,
  ``GIT_WORK_TREE``), hooks, fsmonitor, ``ext::``, submodules, ssh commands,
  credential helpers, pack hooks and redirects are off, and the global and
  system config are not read. ``fetch`` and ``push`` go to the project's own
  URL (``HARBOR_GIT_FETCH_URL``, from Harbor's config), never to what the
  repository's config names, authenticated only with the project's token, the
  way device proof's fetch is (an ``http.extraheader`` passed by environment).
  A repository whose config rewrites URLs is refused.
* curl resolves each host first and refuses loopback, link-local, private and
  reserved addresses, then pins curl to the checked address (``--resolve``),
  with no ``.curlrc``, no redirects, no URL globs and only http(s).
* The project's token is never in a command's environment, except as git's
  push/fetch header.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from harbor.operator_guard import (
    COMMAND_TIMEOUT_SECONDS,
    REMOTE,
    Plan,
    blocked_address,
    plan_command,
    plan_paths,
)
from harbor.permission_delegation import (
    _ALWAYS_SECRET,
    OperatorOutcome,
    redact,
    secret_values,
    truncate,
)

# What the commands Harbor runs may see: where programs and platform tools
# live, the user and locale. No Harbor setting and no credential.
ENV_PASSTHROUGH = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ",
    "ANDROID_HOME", "ANDROID_SDK_ROOT", "JAVA_HOME", "DEVELOPER_DIR",
)
# Settings on top of safe_git.HARDENING/LOCAL_HARDENING for every delegated git command.
GIT_NEUTRAL = (
    "-c", "credential.helper=",
    "-c", "core.sshCommand=",
    "-c", "uploadpack.packObjectsHook=",
    "-c", "http.followRedirects=false",
    "-c", "protocol.allow=never",
    "-c", "protocol.https.allow=always",
)


class _Unsafe(ValueError):
    """A command that failed its check immediately before running."""


def ticket_branch(ticket: str) -> str:
    """The branch Harbor creates for ``ticket`` (harbor.worktree), the only one a delegated push updates."""

    from harbor.worktree import WorktreeConfinementError, _safe_ticket
    try:
        return f"harbor/{_safe_ticket(ticket)}"
    except WorktreeConfinementError:
        return ""


@dataclass
class CommandExecutor:
    """Runs checked commands for permission blockers. Nothing here asks a model anything."""

    # The project's GitHub settings (HARBOR_GIT_FETCH_URL, HARBOR_GITHUB_TOKEN_ENV and
    # the token under that name), from github_operator_env.
    env: Mapping[str, str] = field(default_factory=dict)
    secret_names: tuple[str, ...] = ()
    # The operator's checkout of the project; a worktree's git metadata must belong to it.
    repo: Path | None = None
    base_branch: str = "main"
    # Where per-ticket temp directories are created (default: the system temp directory).
    temp_root: Path | None = None
    timeout_seconds: float = COMMAND_TIMEOUT_SECONDS
    model: str = ""  # receipts keep a model column; Harbor's own runs leave it empty

    def temp_dir(self, ticket: str) -> Path:
        """The per-ticket temp directory (TMPDIR, and the only path allowed outside the worktree)."""

        name = re.sub(r"[^A-Za-z0-9_.-]", "_", ticket) or "ticket"
        root = Path(self.temp_root) if self.temp_root is not None else Path(tempfile.gettempdir())
        return (root / "harbor-operator" / name).resolve()

    def environment(self, worktree: Path, ticket: str = "") -> dict[str, str]:
        """The environment of a non-git command: minimal, with no credential and no Harbor setting."""

        from harbor.safe_git import safe_path

        start = os.environ
        env = {name: start[name] for name in ENV_PASSTHROUGH if start.get(name)}
        env.update({name: value for name, value in start.items() if name.startswith("LC_")})
        env["PATH"] = safe_path(env.get("PATH", os.defpath), outside=Path(worktree).resolve())
        env["TMPDIR"] = str(self.temp_dir(ticket or Path(worktree).name))
        env["PWD"] = str(worktree)
        return env

    def _token(self) -> str:
        name = str(self.env.get("HARBOR_GITHUB_TOKEN_ENV") or "")
        return str(self.env.get(name) or os.environ.get(name) or "").strip() if name else ""

    def secrets(self, worktree: Path, ticket: str = "") -> tuple[str, ...]:
        """Every credential value a command's output could carry: the project token and Harbor's own."""

        values = set(secret_values(dict(self.env), self.secret_names)) | set(
            secret_values(os.environ, (*self.secret_names, *_ALWAYS_SECRET)))
        token = self._token()
        if token:
            import base64
            values |= {token, base64.b64encode(f"x-access-token:{token}".encode()).decode()}
        return tuple(sorted((v for v in values if len(v) >= 4), key=len, reverse=True))

    async def run(self, *, ticket: str, commands: Sequence[str], cwd: Path, worktree: Path,
                  reason: str = "") -> OperatorOutcome:
        return await asyncio.to_thread(self._run, ticket, list(commands), Path(cwd), Path(worktree))

    # --- execution -------------------------------------------------------------------------

    def _run(self, ticket: str, commands: list[str], cwd: Path, worktree: Path) -> OperatorOutcome:
        worktree = worktree.resolve()
        secrets = self.secrets(worktree, ticket)
        temp = self.temp_dir(ticket)
        temp.mkdir(mode=0o700, parents=True, exist_ok=True)
        roots = [worktree, temp]
        branch = ticket_branch(ticket)
        results: list[dict] = []
        for command in commands:
            shown = redact(truncate(command, 2_000), secrets)
            try:
                plan = plan_command(command, base_branch=self.base_branch, ticket_branch=branch, secrets=secrets)
                plan_paths(plan, cwd, roots)  # again, right before it runs
                code, out, err = self._execute(plan, cwd, worktree, ticket)
            except ValueError as exc:
                return OperatorOutcome("refused", redact(f"Harbor did not run {shown!r}: {exc}", secrets),
                                       tuple(results), self.model)
            except OSError as exc:
                return OperatorOutcome("failed", redact(f"Harbor could not run {shown!r}: {exc}", secrets),
                                       tuple(results), self.model)
            results.append({
                "command": shown, "ran": True, "exit_code": code,
                "stdout": redact(truncate(out), secrets), "stderr": redact(truncate(err), secrets),
            })
        return OperatorOutcome("ran", "", tuple(results), self.model)

    def _execute(self, plan: Plan, cwd: Path, worktree: Path, ticket: str) -> tuple[int, str, str]:
        if plan.kind == "git":
            argv, env, cwd = self._git(plan, worktree)
        else:
            env = self.environment(worktree, ticket)
            argv = list(plan.argv)
            if plan.kind == "curl":
                argv = self._curl(plan)
            found = shutil.which(argv[0], path=env.get("PATH"))
            if found is None:
                raise _Unsafe(f"{argv[0]} is not installed on Harbor's PATH")
            argv[0] = found
        stdout_fd = None
        if plan.stdout is not None:
            flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if plan.append else os.O_TRUNC)
            if plan.stdout != "/dev/null":
                flags |= os.O_NOFOLLOW
            stdout_fd = os.open(os.path.normpath(cwd / plan.stdout), flags, 0o644)
        try:
            done = subprocess.run(
                argv, cwd=str(cwd), env=env, shell=False, stdin=subprocess.DEVNULL,
                stdout=stdout_fd if stdout_fd is not None else subprocess.PIPE,
                stderr=subprocess.STDOUT if plan.merge_stderr else subprocess.PIPE,
                timeout=self.timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            def text(value):
                return value.decode("utf-8", "replace") if isinstance(value, bytes) else (value or "")
            return 124, text(exc.stdout), text(exc.stderr) + f"\n[Harbor stopped it after {self.timeout_seconds:g}s]"
        finally:
            if stdout_fd is not None:
                os.close(stdout_fd)
        out = (done.stdout or b"").decode("utf-8", "replace") if stdout_fd is None else ""
        err = (done.stderr or b"").decode("utf-8", "replace") if not plan.merge_stderr else ""
        return done.returncode, out, err

    def _git(self, plan: Plan, worktree: Path) -> tuple[list[str], dict[str, str], Path]:
        from harbor.safe_git import IGNORE_SUBMODULES, git_argv, git_env, safe_path, worktree_git_dirs

        if self.repo is None:
            raise _Unsafe("Harbor does not know the project's checkout, so it runs no git here")
        work, git_dir, common = worktree_git_dirs(worktree, self.repo)  # UnsafeGitDirectory is a ValueError
        env = git_env(network=False)
        env["PATH"] = safe_path(env.get("PATH", os.defpath), outside=work)
        env.update(GIT_DIR=str(git_dir), GIT_COMMON_DIR=str(common), GIT_WORK_TREE=str(work),
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        args = list(plan.argv[1:])
        if args[0] == "status":
            args.insert(1, IGNORE_SUBMODULES)
        if plan.network:
            url = str(self.env.get("HARBOR_GIT_FETCH_URL") or "")
            if urlsplit(url).scheme != "https":
                raise _Unsafe("Harbor has no configured https URL for this project's repository")
            self._refuse_url_rewrites(common, env)
            args = [url if arg == REMOTE else arg for arg in args]
            from harbor.device_proof import _auth_env
            env.update(_auth_env(url, self._token() or None))
        return git_argv(*GIT_NEUTRAL, *args, network=plan.network), env, work

    @staticmethod
    def _refuse_url_rewrites(common: Path, env: Mapping[str, str]) -> None:
        found = subprocess.run(
            ["git", "config", "--file", str(common / "config"), "--includes", "--name-only", "--get-regexp",
             r"^url\..*\.(insteadof|pushinsteadof)$"],
            env=dict(env), capture_output=True, text=True, timeout=30,
        )
        if found.stdout.strip():
            raise _Unsafe("the repository's config rewrites URLs (url.*.insteadOf), so Harbor does not fetch or push")

    def _curl(self, plan: Plan) -> list[str]:
        pins = []
        for url in plan.urls:
            parts = urlsplit(url)
            host = parts.hostname or ""
            port = parts.port or (443 if parts.scheme == "https" else 80)
            try:
                literal = blocked_address(host)
            except ValueError:
                literal = None
            if literal is not None:
                if literal:
                    raise _Unsafe(f"curl to the address {host} is not delegated")
                continue
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except OSError as exc:
                raise _Unsafe(f"cannot resolve {host}: {exc}") from exc
            addresses = sorted({info[4][0] for info in infos})
            if not addresses or any(blocked_address(address) for address in addresses):
                raise _Unsafe(f"{host} resolves to a loopback, link-local, private or reserved address")
            first = addresses[0]
            pins += ["--resolve", f"{host}:{port}:{'[' + first + ']' if ':' in first else first}"]
        # -q first: no .curlrc. No redirects, no globs, http(s) only, pinned to the checked address.
        return ["curl", "-q", "--proto", "=http,https", "--max-redirs", "0", "-g", *pins, *plan.argv[1:]]


__all__ = ["CommandExecutor", "ENV_PASSTHROUGH", "GIT_NEUTRAL", "ticket_branch"]

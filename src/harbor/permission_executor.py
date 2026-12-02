"""Harbor runs a builder's permission-blocked commands itself: argv lists, no shell, no model.

Each command runs in its own process group with capped output and a timeout,
and the whole group is killed afterwards. A command never sees a worktree
path. It writes into a fresh private directory, and Harbor copies the file in
through ``O_NOFOLLOW`` directory descriptors at the moment of use. git runs
only through :mod:`harbor.safe_git`, to the project's configured URL, with
only the project token.
"""

from __future__ import annotations

import asyncio
import os
import selectors
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from harbor.operator_guard import COMMAND_TIMEOUT_SECONDS, REMOTE, Plan, plan_command, worktree_path
from harbor.permission_delegation import _ALWAYS_SECRET, OperatorOutcome, redact, secret_values, truncate

# What the commands Harbor runs may see: where programs and platform tools
# live, the user and locale. No Harbor setting and no credential.
ENV_PASSTHROUGH = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TZ",
                   "ANDROID_HOME", "ANDROID_SDK_ROOT", "JAVA_HOME", "DEVELOPER_DIR")
# On top of safe_git.HARDENING/LOCAL_HARDENING for every delegated git command.
GIT_NEUTRAL = ("-c", "credential.helper=", "-c", "core.sshCommand=", "-c", "uploadpack.packObjectsHook=",
               "-c", "http.followRedirects=false", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always")
MAX_CAPTURE_BYTES = 1 << 20  # stdout plus stderr kept from one command
MAX_FILE_BYTES = 200 << 20  # a file a command writes for the worktree


class _Unsafe(ValueError):  # a command or file that failed its check at the moment of use
    pass


def ticket_branch(ticket: str) -> str:
    """The branch Harbor creates for ``ticket`` (harbor.worktree), the only one a delegated push updates."""

    from harbor.worktree import WorktreeConfinementError, _safe_ticket
    with suppress(WorktreeConfinementError):
        return f"harbor/{_safe_ticket(ticket)}"
    return ""


def _walk(worktree: Path, relative: str) -> tuple[int, str]:
    """A descriptor for the parent directory of ``relative`` inside ``worktree``, never following a symlink."""

    parts = PurePosixPath(relative).parts
    fd = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if part in {"", ".", ".."}:
                raise _Unsafe(f"{relative} is not a plain worktree path")
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException as exc:
        os.close(fd)
        if isinstance(exc, OSError):
            raise _Unsafe(f"{relative}: a directory on the way is missing or is a symlink ({exc.strerror})") from exc
        raise
    return fd, parts[-1]


def _copy(src: int, dst: int) -> None:
    total = 0
    while chunk := os.read(src, 1 << 16):
        total += len(chunk)
        if total > MAX_FILE_BYTES:
            raise _Unsafe(f"the file is larger than {MAX_FILE_BYTES >> 20} MiB")
        os.write(dst, chunk)


def write_from(source: Path, worktree: Path, relative: str) -> None:
    """Write a fresh temp file beside ``relative``, then rename it over (never through) a link swapped in there."""

    with ExitStack() as stack:
        src = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        stack.callback(os.close, src)
        if not stat.S_ISREG(os.fstat(src).st_mode):
            raise _Unsafe("the command did not produce a regular file")
        parent, name = _walk(worktree, relative)
        stack.callback(os.close, parent)
        with suppress(FileNotFoundError):
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise _Unsafe(f"{relative} exists and is not a regular file with a single link")
        temp = f".{name}.harbor-{os.urandom(8).hex()}"
        dst = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent)
        try:
            try:
                _copy(src, dst)
            finally:
                os.close(dst)
            os.rename(temp, name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            with suppress(OSError):
                os.unlink(temp, dir_fd=parent)
            raise


def run_bounded(argv: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout: float,
                stdout_file: Path | None = None, watch: Path | None = None) -> tuple[int, str, str]:
    """Run ``argv`` in its own process group; cap what it may print or write, and kill the group when done."""

    process = subprocess.Popen(list(argv), cwd=str(cwd), env=dict(env), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    sink = open(stdout_file, "xb") if stdout_file is not None else None
    out_fd, err_fd = process.stdout.fileno(), process.stderr.fileno()
    captured = {out_fd: bytearray(), err_fd: bytearray()}
    written, note = 0, ""
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        for stream in (process.stdout, process.stderr):
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map() and not note:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                note = f"Harbor stopped it after {timeout:g}s"
                break
            if watch is not None and os.path.exists(watch) and os.path.getsize(watch) > MAX_FILE_BYTES:
                note = f"Harbor stopped it: output over {MAX_FILE_BYTES >> 20} MiB"
                break
            for key, _ in selector.select(min(remaining, 1.0)):
                chunk = os.read(key.fd, 1 << 16)
                if not chunk:
                    selector.unregister(key.fileobj)
                elif sink is not None and key.fileobj is process.stdout:
                    written += len(chunk)
                    if written > MAX_FILE_BYTES:
                        note = f"Harbor stopped it: output over {MAX_FILE_BYTES >> 20} MiB"
                    else:
                        sink.write(chunk)
                elif sum(map(len, captured.values())) + len(chunk) > MAX_CAPTURE_BYTES:
                    note = f"Harbor stopped it: output over {MAX_CAPTURE_BYTES >> 10} KiB"
                else:
                    captured[key.fd] += chunk
    try:
        code = 124 if note else process.wait(timeout=max(deadline - time.monotonic(), 0.1))
    except subprocess.TimeoutExpired:
        code, note = 124, f"Harbor stopped it after {timeout:g}s"
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)  # the whole group, stragglers included
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()
        process.stdout.close()
        process.stderr.close()
        if sink is not None:
            sink.close()
    out = captured[out_fd].decode("utf-8", "replace")
    err = captured[err_fd].decode("utf-8", "replace") + (f"\n[{note}]" if note else "")
    return code, out, err


@dataclass
class CommandExecutor:
    """Runs checked commands for permission blockers. Nothing here asks a model anything."""

    env: Mapping[str, str] = field(default_factory=dict)  # github_operator_env: fetch URL and project token
    secret_names: tuple[str, ...] = ()
    repo: Path | None = None  # the operator's checkout; a worktree's git metadata must belong to it
    base_branch: str = "main"
    private_root: Path | None = None  # default: $XDG_STATE_HOME/harbor/permission-runs
    timeout_seconds: float = COMMAND_TIMEOUT_SECONDS
    model: str = ""  # receipts keep a model column; Harbor's own runs leave it empty

    def _private_dir(self) -> Path:
        root = self.private_root
        if root is None:
            state = os.environ.get("XDG_STATE_HOME", "")
            root = (Path(state) if os.path.isabs(state) else Path.home() / ".local" / "state") / "harbor" / \
                "permission-runs"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(root)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise _Unsafe(f"{root} is not a private directory owned by Harbor's user (mode 0700)")
        return Path(tempfile.mkdtemp(prefix="run-", dir=root))

    def environment(self, private: Path) -> dict[str, str]:
        """The environment of a non-git command: minimal, with no credential and no Harbor setting."""

        env = {name: os.environ[name] for name in ENV_PASSTHROUGH if os.environ.get(name)}
        env.update({name: value for name, value in os.environ.items() if name.startswith("LC_")})
        env.update(TMPDIR=str(private), PWD=str(private))
        return env

    def _token(self) -> str:
        name = str(self.env.get("HARBOR_GITHUB_TOKEN_ENV") or "")
        return str(self.env.get(name) or os.environ.get(name) or "").strip() if name else ""

    def secrets(self, worktree: Path | None = None, ticket: str = "") -> tuple[str, ...]:
        """Every credential value a command's output could carry: the project token and Harbor's own."""

        values = set(secret_values(dict(self.env), self.secret_names)) | set(
            secret_values(os.environ, (*self.secret_names, *_ALWAYS_SECRET)))
        if token := self._token():
            import base64
            values |= {token, base64.b64encode(f"x-access-token:{token}".encode()).decode()}
        return tuple(sorted((v for v in values if len(v) >= 4), key=len, reverse=True))

    async def run(self, *, ticket: str, commands: Sequence[str], cwd: Path, worktree: Path,
                  reason: str = "") -> OperatorOutcome:
        return await asyncio.to_thread(self._run, ticket, list(commands), Path(cwd), Path(worktree))

    def _run(self, ticket: str, commands: list[str], cwd: Path, worktree: Path) -> OperatorOutcome:
        worktree = worktree.resolve()
        secrets = self.secrets()
        results: list[dict] = []
        for command in commands:
            shown = redact(truncate(command, 2_000), secrets)
            private = None
            try:
                plan = plan_command(command, base_branch=self.base_branch, ticket_branch=ticket_branch(ticket),
                                    secrets=secrets)
                private = self._private_dir()
                code, out, err = self._execute(plan, cwd, worktree, private)
            except ValueError as exc:
                return OperatorOutcome("refused", redact(f"Harbor did not run {shown!r}: {exc}", secrets),
                                       tuple(results), self.model)
            except OSError as exc:
                return OperatorOutcome("failed", redact(f"Harbor could not run {shown!r}: {exc}", secrets),
                                       tuple(results), self.model)
            finally:
                if private is not None:
                    shutil.rmtree(private, ignore_errors=True)
            results.append({"command": shown, "ran": True, "exit_code": code,
                            "stdout": redact(truncate(out), secrets), "stderr": redact(truncate(err), secrets)})
        return OperatorOutcome("ran", "", tuple(results), self.model)

    def _execute(self, plan: Plan, cwd: Path, worktree: Path, private: Path) -> tuple[int, str, str]:
        argv, stdout_file, output = list(plan.argv), None, None
        if plan.output is not None:
            index, word = plan.output
            output = (private / f"output{PurePosixPath(word).suffix}", worktree_path(word, cwd, worktree))
            if index is None:
                stdout_file = output[0]
            else:
                argv[index] = str(output[0])
        if plan.kind == "git":
            argv, env, run_in = self._git(plan, worktree)
        else:
            env, run_in = self.environment(private), private
        found = shutil.which(argv[0], path=env.get("PATH", os.defpath))
        if found is None:
            raise _Unsafe(f"{argv[0]} is not installed on Harbor's PATH")
        code, out, err = run_bounded([found, *argv[1:]], cwd=run_in, env=env, timeout=self.timeout_seconds,
                                     stdout_file=stdout_file, watch=output[0] if output else None)
        if output is not None and code == 0:
            write_from(output[0], worktree, output[1])
        return code, out, err

    def _git(self, plan: Plan, worktree: Path) -> tuple[list[str], dict[str, str], Path]:
        from harbor.safe_git import git_argv, git_env, safe_path, worktree_git_dirs

        if self.repo is None:
            raise _Unsafe("Harbor does not know the project's checkout, so it runs no git here")
        work, git_dir, common = worktree_git_dirs(worktree, self.repo)  # UnsafeGitDirectory is a ValueError
        env = git_env(network=False)
        env["PATH"] = safe_path(env.get("PATH", os.defpath), outside=work)
        env.update(GIT_DIR=str(git_dir), GIT_COMMON_DIR=str(common), GIT_WORK_TREE=str(work),
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        args = list(plan.argv[1:])
        if plan.network:
            url = str(self.env.get("HARBOR_GIT_FETCH_URL") or "")
            if urlsplit(url).scheme != "https":
                raise _Unsafe("Harbor has no configured https URL for this project's repository")
            rewrites = subprocess.run(
                ["git", "config", "--file", str(common / "config"), "--includes", "--name-only", "--get-regexp",
                 r"^url\..*\.(insteadof|pushinsteadof)$"], env=env, capture_output=True, text=True, timeout=30)
            if rewrites.stdout.strip():
                raise _Unsafe("the repository's config rewrites URLs (url.*.insteadOf), so Harbor does not fetch "
                              "or push")
            args = [url if arg == REMOTE else arg for arg in args]
            from harbor.device_proof import _auth_env
            env.update(_auth_env(url, self._token() or None))
        return git_argv(*GIT_NEUTRAL, *args, network=plan.network), env, work


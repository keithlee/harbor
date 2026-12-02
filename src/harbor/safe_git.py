"""Git invocations made by Harbor itself, outside any builder sandbox.

Harbor runs git on the host, in the project repository and in builder
worktrees.  A builder can write its whole worktree (including the ``.git``
file that tells git where the repository is), its worktree's admin directory
under ``<common>/worktrees/<name>/``, and the shared object and ref stores.
Without care, any of those can make Harbor's git run a program the builder
chose: a hook, ``core.fsmonitor``, or anything in a config file the builder
planted by pointing ``.git`` at a git directory of its own.

Every call therefore:

* passes :data:`HARDENING` (no hooks, no fsmonitor, no ``ext::`` transport,
  no replace objects) and, for commands that never touch the network,
  :data:`LOCAL_HARDENING` as well;
* runs with every ``GIT_*`` variable removed and ``GIT_CONFIG_NOSYSTEM=1``;
* gets a minimal environment with none of Harbor's credentials, unless it is
  one of the two operator-repository commands that may need to authenticate
  (``fetch`` and ``worktree add``, see :func:`git_env`);
* and, inside a builder worktree, runs only after :func:`worktree_git_dirs`
  has proved, by reading files rather than running git, that the worktree's
  ``.git`` points at this repository's own ``worktrees/<name>`` directory.
  ``GIT_DIR``, ``GIT_COMMON_DIR`` and ``GIT_WORK_TREE`` are then pinned, so git
  does not rediscover the repository from files the builder can rewrite.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence

# ``-c`` overrides every configuration file, including anything they include.
# ``/dev/null`` is not a directory, so no hook can be found under it.
HARDENING: tuple[str, ...] = (
    "--no-replace-objects",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "protocol.ext.allow=never",
    # A submodule is a repository whose config, attributes and hooks are all
    # the builder's.  Harbor never recurses into one: not to check it out,
    # not to fetch it.
    "-c", "submodule.recurse=false",
    "-c", "fetch.recurseSubmodules=false",
)
# For commands that never connect anywhere.  Blanking transport programs
# costs nothing there; ``fetch`` keeps the operator's own ``core.sshCommand``,
# because an empty one would break ssh remotes.
#
# Submodules: to tell whether a submodule's work tree is dirty, ``status`` and
# ``diff`` run git inside it, where the builder's own config (filter drivers,
# fsmonitor) applies.  ``diff.ignoreSubmodules=dirty`` makes that the default,
# but a builder's ``.gitmodules`` can override it per submodule
# (``ignore = none``), so every ``status`` and ``diff`` Harbor runs in a
# worktree must also pass :data:`IGNORE_SUBMODULES` on its command line,
# which nothing in the repository overrides.  ``dirty`` rather than ``all``:
# a changed or added gitlink is still reported (so the protected-path check
# and the cleanup dirty check still see it), without git entering the
# submodule.
LOCAL_HARDENING: tuple[str, ...] = (
    "-c", "core.sshCommand=",
    "-c", "uploadpack.packObjectsHook=",
    "-c", "core.alternateRefsCommand=",
    "-c", "diff.ignoreSubmodules=dirty",
    "-c", "status.submoduleSummary=false",
    # ``objects/info/commit-graph`` is builder-writable and git trusts the
    # parents it lists, so a forged one could move the merge base of the
    # blocker ladder's ``base...HEAD`` diff.  Read parents from the commits.
    "-c", "core.commitGraph=false",
)
IGNORE_SUBMODULES = "--ignore-submodules=dirty"

# What a local git command needs from the environment: where to find git and
# the operator's global config, and the locale.  Nothing else is passed, so no
# credential Harbor holds (GitHub, Linear, model keys, or a project's own
# secrets) can reach a program git runs.
_LOCAL_ENV_KEYS = frozenset({"PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TMPDIR", "TZ", "XDG_CONFIG_HOME"})
# Never needed by git, even to authenticate.
_NEVER_TO_GIT = re.compile(r"(^|_)(LINEAR|ANTHROPIC|OPENAI|CODEX|CLAUDE)(_|$)", re.IGNORECASE)


class UnsafeGitDirectory(ValueError):
    """A directory's git metadata does not point where Harbor created it."""


def git_argv(*args: str, network: bool = False) -> list[str]:
    """Return ``git <args>`` with repository hooks, fsmonitor and other repository programs disabled."""

    return ["git", *HARDENING, *(() if network else LOCAL_HARDENING), *args]


def safe_path(value: str, *, outside: Path | None = None) -> str:
    """``PATH`` without empty or relative entries, and without entries inside ``outside``.

    Git runs with a builder's worktree as its working directory, and Python
    looks ``git`` up on the child's ``PATH``.  An empty entry or ``.`` would
    find a ``git`` the builder planted there, and so would an absolute entry
    inside the worktree (``node_modules/.bin`` for example).
    """

    kept = []
    for entry in value.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        if outside is not None:
            resolved = Path(entry).resolve()
            if resolved == outside or outside in resolved.parents:
                continue
        kept.append(entry)
    return os.pathsep.join(kept) or os.defpath


def git_env(*, network: bool = False, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for one of Harbor's git calls.

    Local commands get only :data:`_LOCAL_ENV_KEYS` (and ``LC_*``).  A network
    command in the operator's repository keeps the rest of the environment, so
    the operator's credential helper (for example ``gh auth git-credential``,
    which reads ``GH_TOKEN``) and ssh agent still work, minus anything that is
    never a git credential.  Both drop every ``GIT_*`` variable first.
    """

    source = os.environ if environ is None else environ
    env: dict[str, str] = {}
    for key, value in source.items():
        if key.upper().startswith("GIT_"):
            continue
        if network:
            if not _NEVER_TO_GIT.search(key):
                env[key] = value
        elif key in _LOCAL_ENV_KEYS or key.startswith("LC_"):
            env[key] = value
    if "PATH" in env:
        env["PATH"] = safe_path(env["PATH"])
    # ``GIT_NO_LAZY_FETCH``: a partial clone fetches a missing object from its
    # promisor remote, running that remote's ``uploadpack`` from a config the
    # builder can write.  Harbor never needs a lazy fetch.
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    if network:
        # The system config is root-owned and is where macOS sets
        # ``credential.helper=osxkeychain``; a fetch still needs it.
        env.pop("GIT_CONFIG_NOSYSTEM")
    return env


def main_git_dir(path: Any) -> Path | None:
    """The common git directory of the repository at ``path`` (or above it), read without running git.

    A worktree's ``.git`` file points at ``<common>/worktrees/<name>``, whose
    ``commondir`` names the common directory. Nothing in the repository's
    config is consulted.  Use this only on the operator's own checkout: inside
    a builder worktree every file it reads is the builder's (see
    :func:`worktree_git_dirs`).
    """

    if not path:
        return None
    start = Path(str(path)).expanduser()
    for directory in (start, *start.parents):
        dot = directory / ".git"
        if dot.is_dir():
            return dot.resolve()
        if dot.is_file():
            text = dot.read_text(encoding="utf-8", errors="replace").strip()
            if not text.startswith("gitdir:"):
                return None
            admin = (directory / text.split(":", 1)[1].strip()).resolve()
            common = admin / "commondir"
            if common.is_file():
                return (admin / common.read_text(encoding="utf-8").strip()).resolve()
            return admin
    return None


def _read_pointer(path: Path, prefix: str = "") -> str:
    if path.is_symlink() or not path.is_file():
        raise UnsafeGitDirectory(f"{path} is missing or not a regular file")
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        raise UnsafeGitDirectory(f"{path} is unreadable: {exc.strerror or exc}") from exc
    if "\n" in text or not text.startswith(prefix):
        raise UnsafeGitDirectory(f"{path} is not a git pointer file")
    return text[len(prefix):].strip()


def worktree_git_dirs(worktree: str | Path, repo: str | Path) -> tuple[Path, Path, Path]:
    """Return ``(work_tree, git_dir, common_dir)`` for running git in ``worktree``, or fail closed.

    ``repo`` is the operator's checkout Harbor was configured with; its common
    git directory is the only one a builder worktree may use.  ``worktree``
    must be a linked worktree of it: its ``.git`` file must name
    ``<common>/worktrees/<name>``, that directory's ``commondir`` must lead
    back to ``<common>`` and its ``gitdir`` back to this worktree.  A ``.git``
    redirected to a git directory the builder made, or to another ticket's
    worktree, raises :class:`UnsafeGitDirectory` before git ever runs.
    ``repo`` itself is accepted as-is.
    """

    common = main_git_dir(repo)
    if common is None:
        raise UnsafeGitDirectory(f"{repo} is not a git checkout")
    work = Path(worktree).expanduser().resolve()
    dot = work / ".git"
    if work == Path(repo).expanduser().resolve() and dot.is_dir() and not dot.is_symlink():
        return work, dot.resolve(), common
    admin = (work / _read_pointer(dot, "gitdir:")).resolve()
    if admin.parent != common / "worktrees":
        raise UnsafeGitDirectory(f"{dot} points outside {common / 'worktrees'}: {admin}")
    if (admin / _read_pointer(admin / "commondir")).resolve() != common:
        raise UnsafeGitDirectory(f"{admin / 'commondir'} does not lead back to {common}")
    if (admin / _read_pointer(admin / "gitdir")).resolve() != dot.resolve():
        raise UnsafeGitDirectory(f"{admin / 'gitdir'} belongs to a different worktree")
    # Git reads ``config.worktree`` from the admin directory, which the builder
    # can write, whenever the repository enables ``extensions.worktreeConfig``.
    if os.path.lexists(admin / "config.worktree"):
        raise UnsafeGitDirectory(f"{admin / 'config.worktree'} could carry builder-written git config")
    return work, admin, common


def _remote_program_overrides(*, environ: Mapping[str, str] | None = None) -> list[str]:
    """Pin the ssh command a ``fetch`` runs, whatever the repository config says.

    The repository config is shared with builder worktrees, so a builder
    that set ``core.sshCommand`` there would have Harbor run its command on
    the host.  The operator's own global setting is kept, read from the
    global config file alone.  (``remote.<name>.uploadpack`` cannot be
    overridden with ``-c``: git uses the first value it reads.  ``run_git``
    passes ``--upload-pack`` instead.)
    """

    configured = subprocess.run(
        git_argv("-C", "/", "config", "--global", "--get", "core.sshCommand"), cwd="/", env=git_env(environ=environ),
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    return ["-c", f"core.sshCommand={configured or 'ssh'}"]


def _refused_fetch_config(repo: str | Path, source: str, *, environ: Mapping[str, str] | None = None) -> str:
    """Why a ``fetch`` of ``source`` in ``repo`` must not run, or ``""``.

    The repository's own config (``.git/config`` and what it includes) is
    shared with builder worktrees, and none of these settings can be undone
    with ``-c``, because git uses the first value it reads:

    * ``core.gitProxy``: a command git runs for ``git://`` URLs;
    * ``remote.<name>.vcs``: a ``git-remote-<vcs>`` helper program;
    * ``url.<base>.insteadOf`` matching ``source``: sends the fetch elsewhere.

    The operator's global and system config are not the builder's, and are
    not checked.
    """

    listed = subprocess.run(
        git_argv("-C", str(repo), "config", "--local", "--includes", "--get-regexp",
                 r"^(core\.gitproxy|remote\..*\.vcs|url\..*\.insteadof)$"),
        cwd=str(repo), env=git_env(environ=environ), capture_output=True, text=True, check=False,
    )
    if listed.returncode not in (0, 1):
        return f"cannot read the configuration of {repo}: {listed.stderr.strip()}"
    found = []
    for line in listed.stdout.splitlines():
        key, _, value = line.partition(" ")
        if not key.endswith(".insteadof") or (value and source.startswith(value)):
            found.append(key)
    return f"{', '.join(sorted(set(found)))} in the repository config would redirect or run a program" if found else ""


def run_git(repo: str | Path, *args: str, timeout: float | None = None, check: bool = False,
            environ: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run hardened git in the operator's repository ``repo``.

    Only ``fetch`` and ``worktree add`` keep the operator's credentials:
    ``fetch`` talks to the remote, and ``worktree add`` checks out files,
    which runs the operator's own smudge filters (Git LFS downloads).
    """

    network = args[:1] == ("fetch",) or args[:2] == ("worktree", "add")
    overrides: list[str] = []
    if args[:1] == ("fetch",):
        source = next((arg for arg in args[1:] if not arg.startswith("-")), "")
        refused = _refused_fetch_config(repo, source, environ=environ)
        if refused:
            return subprocess.CompletedProcess(["git", *args], 128, "", f"Harbor refused to fetch: {refused}\n")
        overrides = _remote_program_overrides(environ=environ)
        # Never the builder-writable ``remote.<name>.uploadpack``, which local
        # and ssh transports run through the shell.
        args = ("fetch", "--upload-pack=git-upload-pack", *args[1:])
    return subprocess.run(
        git_argv("-C", str(repo), *overrides, *args, network=network),
        cwd=str(repo), env=git_env(network=network, environ=environ),
        capture_output=True, text=True, timeout=timeout, check=check,
    )


def run_git_batch(repo: str | Path, *args: str, input: bytes, timeout: float | None = None) -> subprocess.CompletedProcess[bytes]:
    """Run local hardened git in the operator's repository ``repo`` with binary ``input`` and output."""

    return subprocess.run(
        git_argv("-C", str(repo), *args), cwd=str(repo), env=git_env(), input=input,
        capture_output=True, timeout=timeout, check=False,
    )


def run_worktree_git(worktree: str | Path, repo: str | Path, *args: str, timeout: float | None = None,
                     check: bool = False, environ: Mapping[str, str] | None = None,
                     index_file: str | Path | None = None, input: str | None = None,
                     errors: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run hardened, credential-free git in a builder ``worktree`` of ``repo``, pinned to verified git dirs.

    With ``errors`` (``"replace"``, say) output is decoded as UTF-8 with that
    handler, so a caller reading path names survives non-UTF-8 names; without
    it, the locale encoding is used strictly, as before.
    Raises :class:`UnsafeGitDirectory` without running git when the worktree's
    metadata does not belong to ``repo``.  ``index_file`` replaces the
    worktree's own index (which the builder can write) with one Harbor made.
    """

    work, git_dir, common = worktree_git_dirs(worktree, repo)
    env = git_env(environ=environ)
    env["PATH"] = safe_path(env.get("PATH", os.defpath), outside=work)
    env.update(GIT_DIR=str(git_dir), GIT_COMMON_DIR=str(common), GIT_WORK_TREE=str(work))
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(Path(index_file).resolve())
    if args and args[0] in {"status", "diff"}:
        # Whatever the caller passed, never let git enter a submodule.
        args = (args[0], IGNORE_SUBMODULES, *(a for a in args[1:] if not a.startswith("--ignore-submodules")))
    # A scratch index is Harbor's own file: never split it into a shared
    # index beside the builder's, and always checksum it.
    scratch = ("-c", "core.splitIndex=false", "-c", "index.skipHash=false") if index_file is not None else ()
    return subprocess.run(
        git_argv(*scratch, *args), cwd=str(work), env=env, input=input,
        capture_output=True, text=True, encoding="utf-8" if errors else None, errors=errors,
        timeout=timeout, check=check,
    )


def nul_paths(output: str) -> list[str]:
    """Split ``git ... -z`` output into paths, exactly as git stored them (no C-quoting)."""

    return [item for item in output.split("\0") if item]


def hidden_index_entries(worktree: str | Path, repo: str | Path, *, timeout: float | None = None) -> list[str]:
    """Index entries flagged ``assume-unchanged`` or ``skip-worktree`` in a builder ``worktree``.

    Git does not compare such a file with the work tree, so ``diff`` and
    ``status`` never report an edit to it.  ``ls-files -v`` tags an
    assume-unchanged entry with a lower-case letter and a skip-worktree entry
    with ``S`` (``s`` for both).  Raises ``CalledProcessError`` when git fails.
    """

    listed = run_worktree_git(worktree, repo, "ls-files", "-z", "-v", timeout=timeout, check=True).stdout
    hidden = []
    for record in nul_paths(listed):
        tag, _, path = record.partition(" ")
        if path and (tag.islower() or tag == "S"):
            hidden.append(path)
    return hidden


__all__ = [
    "HARDENING", "IGNORE_SUBMODULES", "LOCAL_HARDENING", "UnsafeGitDirectory", "git_argv", "git_env",
    "hidden_index_entries", "main_git_dir", "nul_paths", "run_git", "run_git_batch", "run_worktree_git", "safe_path",
    "worktree_git_dirs",
]

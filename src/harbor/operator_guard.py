"""What Harbor itself will run for a builder's permission blocker: an allowlist, then a checked plan.

Harbor runs these commands itself (``harbor.permission_executor``), one at a
time with ``subprocess`` and no shell, so nothing a model reads or says can
change what runs. This module decides what may run and how:

* One program per command: no ``;``, ``&&``, ``||``, ``|``, subshells,
  background jobs or here-documents. The only redirects are ``> FILE``,
  ``>> FILE`` and ``2>&1``, which Harbor applies itself. No ``$`` or backtick
  expansion, globs, ``~`` or ``VAR=value`` prefix.
* Programs by bare name only, from a short allowlist with argument shapes
  parsed here: basic file and text tools, git (``status``, ``log``,
  ``rev-parse``, ``branch --show-current``, ``fetch origin [<branch>]`` and
  exactly ``push origin HEAD:refs/heads/harbor/<ticket>``), adb and simctl
  device commands that start no builder program, and curl GET requests.
* Paths: every path argument and redirect target must stay inside the ticket
  worktree or the operator temp directory, may not name ``.git`` or overlap a
  protected path, and may not be or pass through a symlink. Harbor checks this
  again immediately before each command runs (see :func:`checked_path`).
  ``mv`` and ``cp`` move and copy regular files only.
* curl: ``http(s)`` URLs without globs or redirects, never to loopback,
  link-local, private or reserved addresses (literal here; resolved names are
  checked and pinned when the command runs).
* Credentials: no credential value, no environment printing, no word naming a
  credential variable, and never the GitHub CLI (#50).
"""

from __future__ import annotations

import fnmatch
import ipaddress
import os
import re
import shlex
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

MAX_COMMANDS = 10
MAX_COMMAND_CHARS = 2_000
# Each command Harbor runs is stopped after this long; sleep may not ask for more.
COMMAND_TIMEOUT_SECONDS = 300
MAX_SLEEP_SECONDS = 60

_DEVICES = {"/dev/null"}
# Expanded by the shell even inside double quotes.
_EXPANDING = {"$": "variable or command expansion", "`": "command substitution"}
# Expanded only when unquoted.
_UNQUOTED = {"*": "a glob", "?": "a glob", "[": "a glob", "{": "brace expansion", "~": "home-directory expansion"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "mksh", "fish", "csh", "tcsh", "ash", "busybox", "pwsh", "powershell"}
# Programs whose job is to run another program or arbitrary code.
INDIRECT = {
    "env", "xargs", "sudo", "su", "doas", "nohup", "timeout", "gtimeout", "nice", "ionice", "time", "command",
    "builtin", "exec", "eval", "source", ".", "watch", "script", "expect", "parallel", "osascript", "open",
    "awk", "gawk", "mawk", "nawk", "launchctl", "at", "batch", "crontab", "ssh", "scp", "rsync", "chroot",
    "unshare", "nsenter", "flock", "stdbuf", "caffeinate", "arch", "sandbox-exec",
}
_INTERPRETER = re.compile(r"(python|pypy)[0-9.]*|node|nodejs|deno|bun|perl[0-9.]*|ruby[0-9.]*|php[0-9.]*|lua[0-9.]*|"
                          r"tclsh[0-9.]*|wish[0-9.]*|R|Rscript|julia|swift|groovy|jshell|irb|pwsh")
# The GitHub CLI, by program name. Harbor never runs it (see the module docstring).
_GITHUB_CLI = re.compile(r"gh(\.exe)?")
# A credential variable named in a command (``printenv GITHUB_TOKEN``, ``cat SAMPLE_GITHUB_TOKEN``).
_CREDENTIAL_NAME = re.compile(r"[A-Z0-9_]*(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|ACCESS_KEY|PRIVATE_KEY|"
                              r"CREDENTIAL)[A-Z0-9_]*")
_NUMBER = re.compile(r"[0-9]{1,6}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/^~-]{0,199}")
_SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")
_DEVICE_PATH = re.compile(r"/(sdcard|storage/emulated/0|data/local/tmp)/[A-Za-z0-9._/-]{1,200}")
_PLAIN_WORD = re.compile(r"[A-Za-z0-9._@-]{1,200}")
_SIM_DEVICE = re.compile(r"booted|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_SAFE_SCHEMES = ("http://", "https://")
# The only remote name a delegated fetch or push may spell; Harbor maps it to
# the project's configured URL, never to what the repository's config says.
REMOTE = "origin"


class _Refused(ValueError):
    """A command Harbor will not delegate; the message says why."""


@dataclass
class Plan:
    """One checked command: its argv and what Harbor must check and set up before running it."""

    argv: list[str]
    kind: str = "plain"  # "plain" | "git" | "curl"
    # Path arguments (resolved against cwd) and, for mv/cp, the sources that must be regular files.
    paths: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    stdout: str | None = None
    append: bool = False
    merge_stderr: bool = False
    urls: list[str] = field(default_factory=list)
    # git: True for fetch and push, which reach the configured remote URL.
    network: bool = False


def _expansion(command: str) -> str | None:
    """The first shell expansion in ``command``, honouring quotes the way Bash does."""

    if "\n" in command or "\r" in command:
        return "a line break"
    quote = ""
    index = 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            if char == "'":
                quote = ""
        elif char == "\\":
            index += 1  # the next character is literal
        elif quote == '"':
            if char == '"':
                quote = ""
            elif char in _EXPANDING:
                return _EXPANDING[char]
        elif char in "'\"":
            quote = char
        elif char in _EXPANDING:
            return _EXPANDING[char]
        elif char in _UNQUOTED:
            return _UNQUOTED[char]
        index += 1
    return None


def _words(command: str) -> tuple[list[str], str | None, bool, bool]:
    """argv, the stdout redirect target, whether it appends, and whether stderr joins stdout."""

    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens = list(lexer)
    argv: list[str] = []
    target: str | None = None
    append = merge = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token and set(token) <= set(";&|<>()"):
            if token in {">", ">>"}:
                if argv and argv[-1] in {"1", "2"}:
                    if argv[-1] == "2":
                        raise _Refused("only stdout may be redirected to a file (use 2>&1 to join stderr)")
                    argv.pop()
                if target is not None or index + 1 >= len(tokens):
                    raise _Refused("a command may redirect stdout to one file only")
                target, append = tokens[index + 1], token == ">>"
                index += 2
                continue
            if token == ">&" and argv and argv[-1] == "2" and tokens[index + 1:index + 2] == ["1"]:
                argv.pop()
                merge = True
                index += 2
                continue
            raise _Refused(f"{token!r} is not allowed: give one command per entry, with at most > FILE and 2>&1")
        argv.append(token)
        index += 1
    if not argv:
        raise _Refused("no program")
    return argv, target, append, merge


def _flags(args: list[str], allowed: set[str], program: str) -> list[str]:
    """Split ``args`` into flags (each must be in ``allowed``) and the remaining words."""

    words = []
    for arg in args:
        if arg.startswith("-") and arg != "-":
            if arg not in allowed:
                raise _Refused(f"{program} {arg} is not on Harbor's list of delegated flags")
        else:
            words.append(arg)
    return words


def _short_flags(args: list[str], letters: str, program: str) -> list[str]:
    """Like :func:`_flags`, for programs whose flags are single letters that may be combined (``-rf``)."""

    words = []
    for arg in args:
        if arg.startswith("-") and arg != "-":
            if arg.startswith("--") or not set(arg[1:]) <= set(letters):
                raise _Refused(f"{program} {arg} is not on Harbor's list of delegated flags")
        else:
            words.append(arg)
    return words


def _counted(args: list[str], program: str, letters: str) -> list[str]:
    """``head``/``tail``: ``-n N``, ``-c N`` or ``-N``, then paths."""

    words, index = [], 0
    while index < len(args):
        arg = args[index]
        if arg in {f"-{letter}" for letter in letters}:
            if index + 1 >= len(args) or not _NUMBER.fullmatch(args[index + 1]):
                raise _Refused(f"{program} {arg} needs a number")
            index += 2
            continue
        if arg.startswith("-") and not (len(arg) > 1 and _NUMBER.fullmatch(arg[1:])):
            raise _Refused(f"{program} {arg} is not on Harbor's list of delegated flags")
        if not arg.startswith("-"):
            words.append(arg)
        index += 1
    return words


def _git(args: list[str], base_branch: str, ticket_branch: str) -> Plan:
    if not args:
        raise _Refused("git needs a subcommand")
    if args[0].startswith("-c") or args[0].startswith("--config"):
        raise _Refused("git -c can run arbitrary commands through configuration")
    if args[0].startswith("-"):
        raise _Refused(f"git options before the subcommand ({args[0]}) are not delegated")
    sub, rest = args[0], args[1:]
    plan = Plan(["git", *args], kind="git")
    if sub == "status":
        if _flags(rest, {"-s", "--short", "-b", "--branch", "-sb", "--porcelain"}, "git status"):
            raise _Refused("git status takes no paths here")
        return plan
    if sub == "log":
        index = 0
        while index < len(rest):
            arg = rest[index]
            if arg == "-n":
                if index + 1 >= len(rest) or not _NUMBER.fullmatch(rest[index + 1]):
                    raise _Refused("git log -n needs a number")
                index += 2
                continue
            if arg.startswith("-"):
                if arg not in {"--oneline", "--decorate"} and not _NUMBER.fullmatch(arg[1:]):
                    raise _Refused(f"git log {arg} is not on Harbor's list of delegated flags")
            elif not _REVISION.fullmatch(arg) or ".." in arg:
                raise _Refused(f"git log takes only plain revisions here, not {arg!r}")
            index += 1
        return plan
    if sub == "rev-parse":
        if not rest or not set(rest) <= {"HEAD", "--abbrev-ref", "--short", "--show-toplevel"}:
            raise _Refused("git rev-parse is delegated only for HEAD, --abbrev-ref, --short and --show-toplevel")
        return plan
    if sub == "branch":
        if rest != ["--show-current"]:
            raise _Refused("git branch is delegated only as git branch --show-current")
        return plan
    if sub == "fetch":
        if not 1 <= len(rest) <= 2 or rest[0] != REMOTE or (
                len(rest) == 2 and (not _BRANCH.fullmatch(rest[1]) or ".." in rest[1])):
            raise _Refused(f"git fetch is delegated only as git fetch {REMOTE} [<branch>]")
        plan.network = True
        return plan
    if sub == "push":
        base = base_branch.strip() or "main"
        branch = ticket_branch.strip()
        if not branch or branch in {base, f"refs/heads/{base}"} or not _BRANCH.fullmatch(branch) or ".." in branch:
            raise _Refused("git push needs the ticket's own branch, and it is unknown or is the base branch")
        if rest != [REMOTE, f"HEAD:refs/heads/{branch}"]:
            raise _Refused(f"git push is delegated only as git push {REMOTE} HEAD:refs/heads/{branch}")
        plan.network = True
        return plan
    raise _Refused(f"git {sub} is not on Harbor's list of delegated git commands")


def _adb(args: list[str]) -> list[str]:
    index = 0
    while index < len(args) and args[index].startswith("-"):
        if args[index] == "-s":
            if index + 1 >= len(args) or not _SERIAL.fullmatch(args[index + 1]):
                raise _Refused("adb -s needs a device serial")
            index += 2
        elif args[index] in {"-d", "-e"}:
            index += 1
        else:
            raise _Refused(f"adb {args[index]} is not on Harbor's list of delegated flags")
    if index >= len(args):
        raise _Refused("adb needs a subcommand")
    sub, rest = args[index], args[index + 1:]
    if sub == "devices" and rest in ([], ["-l"]):
        return []
    if sub in {"get-state", "get-serialno", "wait-for-device"} and not rest:
        return []
    if sub == "exec-out" and rest == ["screencap", "-p"]:
        return []
    if sub == "logcat" and (rest == ["-d"] or (len(rest) == 3 and rest[:2] == ["-d", "-t"]
                                                and _NUMBER.fullmatch(rest[2]))):
        return []
    if sub == "shell":
        # The device re-parses these words with its own shell, so only plain words pass.
        if len(rest) == 3 and rest[:2] == ["screencap", "-p"] and _DEVICE_PATH.fullmatch(rest[2]) \
                and ".." not in rest[2]:
            return []
        if rest[:1] == ["input"] and len(rest) >= 3:
            action, values = rest[1], rest[2:]
            if action in {"tap", "swipe"} and all(_NUMBER.fullmatch(v) for v in values) and len(values) <= 5:
                return []
            if action == "keyevent" and len(values) == 1 and re.fullmatch(r"[A-Z0-9_]{1,40}", values[0]):
                return []
            if action == "text" and len(values) == 1 and _PLAIN_WORD.fullmatch(values[0]):
                return []
        raise _Refused("adb shell is delegated only for screencap -p <device path> and input tap/swipe/keyevent/text")
    if sub == "pull" and len(rest) == 2 and _DEVICE_PATH.fullmatch(rest[0]) and ".." not in rest[0]:
        return [rest[1]]
    if sub == "push" and len(rest) == 2 and _DEVICE_PATH.fullmatch(rest[1]) and ".." not in rest[1]:
        return [rest[0]]
    if sub == "install":
        words = _flags(rest, {"-r", "-t", "-d"}, "adb install")
        if len(words) == 1 and words[0].endswith(".apk"):
            return words
    raise _Refused(f"adb {sub} is not delegated in this form")


def _xcrun(args: list[str]) -> list[str]:
    if args[:1] != ["simctl"]:
        raise _Refused("xcrun is delegated only for simctl")
    rest = args[1:]
    if rest[:1] == ["list"]:
        words = _flags(rest[1:], {"-j", "--json"}, "xcrun simctl list")
        if len(words) <= 2 and set(words) <= {"devices", "runtimes", "devicetypes", "available", "booted"}:
            return []
    if len(rest) in {4, 5} and rest[0] == "io" and _SIM_DEVICE.fullmatch(rest[1]) and rest[2] == "screenshot":
        tail = rest[3:]
        if len(tail) == 2 and tail[0] in {"--type=png", "--type=jpeg"}:
            tail = tail[1:]
        if len(tail) == 1 and not tail[0].startswith("-"):
            return tail
    raise _Refused("xcrun simctl is delegated only for list and io <device> screenshot <path>")


_CURL_SWITCHES = {"--fail", "--silent", "--show-error", "--head", "--include", "--compressed"}
_CURL_VALUED = {"-o": "path", "--output": "path", "-w": "format", "--write-out": "format", "-m": "number",
                "--max-time": "number", "--retry": "number", "--connect-timeout": "number"}


def blocked_address(address: str) -> bool:
    """Loopback, link-local (cloud metadata), private, multicast, reserved or unspecified."""

    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global or ip.is_multicast


def _url(value: str) -> str:
    if any(char in value for char in "[]{}"):
        raise _Refused(f"curl URL globs are not delegated: {value}")
    parts = urlsplit(value)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not host or parts.username or parts.password:
        raise _Refused(f"only plain http(s) URLs are delegated: {value}")
    if host == "localhost" or host.endswith(".localhost"):
        raise _Refused(f"curl to {host} is not delegated")
    try:
        literal = blocked_address(host)
    except ValueError:
        literal = False  # a name; checked when it is resolved, just before curl runs
    if literal:
        raise _Refused(f"curl to the loopback, link-local, private or reserved address {host} is not delegated")
    return value


def _curl(args: list[str]) -> Plan:
    plan = Plan(["curl", *args], kind="curl")
    index = 0
    while index < len(args):
        arg = args[index]
        name, value = arg, None
        if arg.startswith("--") and "=" in arg:
            name, value = arg.split("=", 1)
        elif arg.startswith("-o") and len(arg) > 2 and not arg.startswith("--"):
            name, value = "-o", arg[2:]
        if name in _CURL_VALUED:
            if value is None:
                if index + 1 >= len(args):
                    raise _Refused(f"curl {name} needs a value")
                value = args[index + 1]
                index += 1
            kind = _CURL_VALUED[name]
            if kind == "path":
                plan.paths.append(value)
            elif kind == "number" and not _NUMBER.fullmatch(value):
                raise _Refused(f"curl {name} needs a number")
            elif kind == "format" and ("%output" in value
                                       or not re.fullmatch(r"[^%@]*(%\{[a-z_]+\}[^%@]*)*", value)):
                raise _Refused("curl -w may only print text and %{variables}")
        elif arg in _CURL_SWITCHES or re.fullmatch(r"-[sSfIi]+", arg):
            pass
        elif arg.startswith("-"):
            raise _Refused(f"curl {arg} is not on Harbor's list of delegated flags (GET requests only, no redirects)")
        else:
            plan.urls.append(_url(arg))
        index += 1
    if not plan.urls:
        raise _Refused("curl needs an http(s) URL")
    return plan


# File tools: the single-letter flags each may combine (``-rf``). No recursive cp.
_FILE_TOOLS = {"ls": "laA1hrtSdF", "cat": "n", "wc": "lcwm", "mkdir": "p", "touch": "", "rm": "rRf"}
_TEXT_TOOLS = {"printf", "echo", "true", "pwd"}


def _program(argv: list[str], base_branch: str, ticket_branch: str) -> Plan:
    program, args = argv[0], argv[1:]
    name = Path(program).name
    if _GITHUB_CLI.fullmatch(name):
        raise _Refused("Harbor never runs the GitHub CLI; use the exact GitHub helper command Harbor gave you "
                       "(the project's token, not the operator's login)")
    if name in {"printenv", "env", "set", "export", "declare"}:
        raise _Refused(f"{name} prints or changes the environment, which holds credentials")
    if "/" in program:
        raise _Refused(f"{program}: Harbor delegates programs by name from its allowlist, never a script or path")
    if name in SHELLS:
        raise _Refused(f"{name} would run commands Harbor cannot check; give the commands themselves")
    if name in INDIRECT:
        raise _Refused(f"{name} runs other commands or code; give the command it would run instead")
    if _INTERPRETER.fullmatch(name):
        raise _Refused(f"{name} runs code Harbor cannot check (inline code or a script); it is not delegated")
    if name in {"ln", "link"}:
        raise _Refused(f"{name} can make paths inside the worktree point outside it")
    if name == "git":
        return _git(args, base_branch, ticket_branch)
    if name == "curl":
        return _curl(args)
    if name == "adb":
        return Plan(argv, paths=_adb(args))
    if name == "xcrun":
        return Plan(argv, paths=_xcrun(args))
    if name in {"head", "tail"}:
        paths = _counted(args, name, "nc")
        if not paths:
            raise _Refused(f"{name} needs a file")
        return Plan(argv, paths=paths)
    if name in {"mv", "cp"}:
        # Regular files only: a directory could carry a symlink to anywhere.
        paths = _short_flags(args, "f", name)
        if len(paths) != 2:
            raise _Refused(f"{name} is delegated only as {name} SOURCE_FILE TARGET")
        return Plan(argv, paths=paths, files=[paths[0]])
    if name in _FILE_TOOLS:
        paths = _short_flags(args, _FILE_TOOLS[name], name)
        if name in {"cat", "wc", "mkdir", "touch", "rm"} and not paths:
            raise _Refused(f"{name} needs a path")
        return Plan(argv, paths=paths)
    if name == "sleep":
        if len(args) != 1 or not _NUMBER.fullmatch(args[0]) or int(args[0]) > MAX_SLEEP_SECONDS:
            raise _Refused(f"sleep takes one number of seconds, at most {MAX_SLEEP_SECONDS}")
        return Plan(argv)
    if name in _TEXT_TOOLS:
        if name == "printf" and any(arg.startswith("-") for arg in args[:1]):
            raise _Refused("printf options are not delegated")
        return Plan(argv)  # text only; the redirect target is still checked
    raise _Refused(f"{name} is not on Harbor's list of delegated programs")


def plan_command(command: str, *, base_branch: str = "main", ticket_branch: str = "",
                 secrets: Sequence[str] = ()) -> Plan:
    """Parse and check one command's text; raise ValueError with the reason when it is not delegated."""

    if len(command) > MAX_COMMAND_CHARS:
        raise _Refused("a command is longer than Harbor delegates")
    if any(value and value in command for value in secrets):
        raise _Refused("a command contains a credential value")
    if secrets:
        from harbor.permission_delegation import redact  # also its reversed, hex and base64 spellings
        if redact(command, secrets) != command:
            raise _Refused("a command contains an encoded credential value")
    what = _expansion(command)
    if what is not None:
        raise _Refused(f"{what} cannot be checked before it runs: {command}")
    try:
        argv, target, append, merge = _words(command)
    except ValueError as exc:
        raise _Refused(f"cannot check command {command!r}: {exc}") from exc
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0]):
        raise _Refused(f"a variable assignment in front of a command is not delegated: {command}")
    named = next((word for word in argv if _CREDENTIAL_NAME.fullmatch(word)), None)
    if named is not None:
        raise _Refused(f"a command names a credential variable: {named}")
    plan = _program(argv, base_branch, ticket_branch)
    plan.stdout, plan.append, plan.merge_stderr = target, append, merge
    return plan


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _static_prefix(pattern: str) -> str:
    cut = len(pattern)
    for char in "*?[":
        found = pattern.find(char)
        if found != -1:
            cut = min(cut, found)
    return pattern[:cut].rstrip("/")


def protected_hit(paths: Iterable[str], patterns: Iterable[str]) -> str | None:
    """The first path that overlaps a protected pattern: a match, inside it, or a directory that contains it."""

    patterns = [p.strip().replace("\\", "/").lstrip("./") for p in patterns if p and p.strip()]
    for path in paths:
        path = path.strip("/")
        if path in {"", "."}:
            if patterns:
                return "."  # the worktree root contains every protected path
            continue
        path = path.lstrip("./")  # the same normalisation as the ladder's protected patterns
        for pattern in patterns:
            prefix = _static_prefix(pattern)
            if (fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern.rstrip("/*") or pattern)
                    or (prefix and (path == prefix or path.startswith(prefix + "/") or prefix.startswith(path + "/")))):
                return path
    return None


def checked_path(word: str, cwd: Path, roots: Sequence[Path], *, must_be_file: bool = False) -> Path:
    """The path ``word`` names, or raise ValueError: outside the roots, ``.git``, or through a symlink.

    The path is built lexically (no symlink is followed), must stay inside one
    of ``roots``, may not have a ``.git`` component, and no existing component
    below the root, the last one included, may be a symlink. Harbor calls this
    when it checks the blocker and again immediately before each command runs.
    """

    if "://" in word or word.startswith("file:"):
        raise _Refused(f"only http(s) URLs are delegated: {word}")
    candidate = Path(os.path.normpath(cwd / word))
    root = next((r for r in roots if _inside(candidate, r)), None)
    if root is None:
        raise _Refused(f"a command reaches outside the ticket worktree: {word}")
    parts = candidate.relative_to(root).parts
    if any(part.casefold() == ".git" for part in parts):
        raise _Refused(f"a command may not touch the worktree's git metadata: {word}")
    current = root
    for part in parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            break  # nothing further exists yet, so nothing further can be a link
        if stat.S_ISLNK(info.st_mode):
            raise _Refused(f"a command reaches through a symlink: {word}")
    if must_be_file:
        try:
            info = os.lstat(candidate)
        except FileNotFoundError as exc:
            raise _Refused(f"{word} does not exist") from exc
        if not stat.S_ISREG(info.st_mode):
            raise _Refused(f"{word} is not a regular file; Harbor moves and copies single files only")
    return candidate


def plan_paths(plan: Plan, cwd: Path, roots: Sequence[Path]) -> list[Path]:
    """Check every path ``plan`` names, right now, and return them."""

    checked = [checked_path(word, cwd, roots, must_be_file=word in plan.files) for word in plan.paths]
    if plan.stdout is not None and plan.stdout not in _DEVICES:
        checked.append(checked_path(plan.stdout, cwd, roots))
    return checked


def command_refusal(
    commands: Sequence[str],
    cwd: Path,
    worktree: Path,
    *,
    protected: Iterable[str] = (),
    temp_dir: Path | None = None,
    secrets: Sequence[str] = (),
    base_branch: str = "main",
    ticket_branch: str = "",
) -> str | None:
    """Why Harbor will not run these commands for the builder, or None when every check passes.

    ``ticket_branch`` is the ticket's own branch (``harbor/<ticket>``), the only
    branch ``git push`` may update; without it no push is delegated.
    """

    worktree = worktree.resolve()
    cwd = Path(os.path.normpath(cwd))
    if not commands:
        return "the blocker names no commands"
    if len(commands) > MAX_COMMANDS:
        return f"the blocker names {len(commands)} commands; Harbor delegates at most {MAX_COMMANDS}"
    if not _inside(cwd, worktree):
        return f"the requested working directory {cwd} is outside the ticket worktree"
    roots = [worktree] + ([temp_dir.resolve()] if temp_dir is not None else [])
    touched: list[str] = []
    try:
        checked_path(str(cwd), worktree, [worktree])
        for command in commands:
            plan = plan_command(command, base_branch=base_branch, ticket_branch=ticket_branch, secrets=secrets)
            for path in plan_paths(plan, cwd, roots):
                if _inside(path, worktree):
                    touched.append(str(path.relative_to(worktree)))
    except ValueError as exc:
        return str(exc)
    hit = protected_hit(touched, list(protected))
    if hit is not None:
        return f"a command touches a protected path: {hit}"
    return None


__all__ = ["COMMAND_TIMEOUT_SECONDS", "INDIRECT", "MAX_COMMANDS", "MAX_COMMAND_CHARS", "Plan", "REMOTE", "SHELLS",
           "blocked_address", "checked_path", "command_refusal", "plan_command", "plan_paths", "protected_hit"]

"""Allowlist checks on the commands First Mate's operator run may execute.

The operator runs outside the builder sandbox, so Harbor runs a command only
when every program in it is on a short allowlist and every argument has a
shape Harbor parses. Anything else is refused with a reason, and the ladder
asks a person. The allowlist covers what permission blockers are for: reaching
devices, the network and the ticket's own remote branch.

* Structure: simple commands joined by ``;``, ``&&``, ``||`` or ``|``, with
  ``>``, ``>>``, ``<`` and ``2>&1``-style redirects. No variable or command
  expansion (``$``, backticks), no globs, no ``~``, no subshells, background
  jobs, here-documents or ``VAR=value`` prefixes.
* Programs, by bare name only (never a path, so no script runs):
  - file tools ``ls``, ``cat``, ``head``, ``tail``, ``wc``, ``mkdir``,
    ``touch``, ``cp``, ``mv``, ``rm``, with a fixed set of flags each, and the
    text tools ``printf``, ``echo``, ``true``, ``pwd`` and ``sleep``;
  - ``git status``, ``git log``, ``git rev-parse``, ``git branch
    --show-current``, ``git fetch <remote> [<branch>]`` and exactly
    ``git push <remote> HEAD:refs/heads/<the ticket's own branch>``. No git
    option before the subcommand, and no other flag, refspec or spelling;
  - ``adb`` (``devices``, ``get-state``, ``get-serialno``,
    ``wait-for-device``, ``exec-out screencap -p``, ``shell screencap -p``,
    ``shell input`` with numeric or plain-word arguments, ``pull``, ``push``,
    ``install`` and ``logcat -d``), none of which runs a program the builder
    chose;
  - ``xcrun simctl list`` and ``xcrun simctl io <device> screenshot``;
  - ``curl`` GET requests to ``http(s)`` URLs with a fixed set of flags (no
    request body, method, config file, headers or ``%output`` in ``-w``).
  Shells, interpreters, package runners and installers, build tools,
  containers, scripts and every other program are refused.
* Paths: every word that names a path on this machine is resolved with
  symlinks followed and must stay inside the ticket worktree or the
  operator's own temp directory, and must not overlap a protected path.
* Credentials: no command may contain a credential value, print the
  environment (``printenv``, ``env``) or name a credential variable.
* No GitHub CLI: Harbor never runs ``gh`` (#50; it would act with the
  operator's own login, not the project's token).
"""

from __future__ import annotations

import fnmatch
import re
import shlex
from collections.abc import Iterable, Sequence
from pathlib import Path

MAX_COMMANDS = 10
MAX_COMMAND_CHARS = 2_000

_JOINERS = {";", "&&", "||", "|"}
_REDIRECTS = {">", ">>", "<", ">|"}
_DEVICES = {"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/stdin"}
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
_REMOTE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/^~-]{0,199}")
_SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")
_DEVICE_PATH = re.compile(r"/(sdcard|storage/emulated/0|data/local/tmp)/[A-Za-z0-9._/-]{1,200}")
_PLAIN_WORD = re.compile(r"[A-Za-z0-9._@-]{1,200}")
_SIM_DEVICE = re.compile(r"booted|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_SAFE_SCHEMES = ("http://", "https://")


class _Refused(ValueError):
    """A command Harbor will not delegate; the message says why."""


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


def _segments(command: str) -> list[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()")
    lexer.whitespace_split = True
    lexer.commenters = ""
    segments: list[list[str]] = [[]]
    for token in lexer:
        if token in _JOINERS:
            if not segments[-1]:
                raise ValueError(f"empty command before {token!r}")
            segments.append([])
            continue
        if token and set(token) <= set(";&|<>()") and token not in _REDIRECTS and token != ">&":
            raise ValueError(f"{token!r} is not allowed (only ;, &&, ||, |, >, >>, < and 2>&1)")
        segments[-1].append(token)
    if not segments[-1]:
        raise ValueError("a command ends with an operator")
    return segments


def _split_redirects(words: list[str]) -> tuple[list[str], list[str]]:
    """Separate redirect targets from argv. ``2>&1`` and ``>&2`` are fine."""

    argv: list[str] = []
    targets: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in _REDIRECTS or word == ">&":
            if argv and argv[-1].isdigit() and argv[-1] in {"0", "1", "2"}:
                argv.pop()  # the file-descriptor number in front of the operator
            if index + 1 >= len(words):
                raise ValueError("a redirect has no target")
            target = words[index + 1]
            if word == ">&":
                if target not in {"1", "2"}:
                    raise ValueError("only 2>&1 and >&2 descriptor redirects are allowed")
            else:
                targets.append(target)
            index += 2
            continue
        argv.append(word)
        index += 1
    return argv, targets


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


def _git(args: list[str], base_branch: str, ticket_branch: str) -> list[str]:
    if not args:
        raise _Refused("git needs a subcommand")
    if args[0].startswith("-c") or args[0].startswith("--config"):
        raise _Refused("git -c can run arbitrary commands through configuration")
    if args[0].startswith("-"):
        raise _Refused(f"git options before the subcommand ({args[0]}) are not delegated")
    sub, rest = args[0], args[1:]
    if sub == "status":
        if _flags(rest, {"-s", "--short", "-b", "--branch", "-sb", "--porcelain"}, "git status"):
            raise _Refused("git status takes no paths here")
        return []
    if sub == "log":
        words, index = [], 0
        while index < len(rest):
            arg = rest[index]
            if arg == "-n":
                if index + 1 >= len(rest) or not _NUMBER.fullmatch(rest[index + 1]):
                    raise _Refused("git log -n needs a number")
                index += 2
                continue
            if arg.startswith("-"):
                if arg not in {"--oneline", "--stat", "--decorate", "--graph"} and not _NUMBER.fullmatch(arg[1:]):
                    raise _Refused(f"git log {arg} is not on Harbor's list of delegated flags")
            elif not _REVISION.fullmatch(arg):
                raise _Refused(f"git log takes only plain revisions here, not {arg!r}")
            index += 1
        return []
    if sub == "rev-parse":
        if not rest or not set(rest) <= {"HEAD", "--abbrev-ref", "--short", "--show-toplevel"}:
            raise _Refused("git rev-parse is delegated only for HEAD, --abbrev-ref, --short and --show-toplevel")
        return []
    if sub == "branch":
        if rest != ["--show-current"]:
            raise _Refused("git branch is delegated only as git branch --show-current")
        return []
    if sub == "fetch":
        if not 1 <= len(rest) <= 2 or not _REMOTE.fullmatch(rest[0]) or (
                len(rest) == 2 and (not _BRANCH.fullmatch(rest[1]) or ".." in rest[1])):
            raise _Refused("git fetch is delegated only as git fetch <remote> [<branch>]")
        return []
    if sub == "push":
        base = base_branch.strip() or "main"
        branch = ticket_branch.strip()
        if not branch or branch in {base, f"refs/heads/{base}"} or not _BRANCH.fullmatch(branch) or ".." in branch:
            raise _Refused("git push needs the ticket's own branch, and it is unknown or is the base branch")
        if len(rest) != 2 or not _REMOTE.fullmatch(rest[0]) or rest[1] != f"HEAD:refs/heads/{branch}":
            raise _Refused(f"git push is delegated only as git push <remote> HEAD:refs/heads/{branch}")
        return []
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
        words = _flags(rest, {"-r", "-t", "-g", "-d"}, "adb install")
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


_CURL_SWITCHES = {"--fail", "--silent", "--show-error", "--location", "--head", "--include", "--compressed"}
_CURL_VALUED = {"-o": "path", "--output": "path", "-w": "format", "--write-out": "format", "-m": "number",
                "--max-time": "number", "--retry": "number", "--connect-timeout": "number"}


def _curl(args: list[str]) -> list[str]:
    paths, urls, index = [], [], 0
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
                paths.append(value)
            elif kind == "number" and not _NUMBER.fullmatch(value):
                raise _Refused(f"curl {name} needs a number")
            elif kind == "format" and ("%output" in value
                                       or not re.fullmatch(r"[^%@]*(%\{[a-z_]+\}[^%@]*)*", value)):
                raise _Refused("curl -w may only print text and %{variables}")
        elif arg in _CURL_SWITCHES or re.fullmatch(r"-[sSfLIi]+", arg):
            pass
        elif arg.startswith("-"):
            raise _Refused(f"curl {arg} is not on Harbor's list of delegated flags (GET requests only)")
        elif arg.startswith(_SAFE_SCHEMES):
            urls.append(arg)
        else:
            raise _Refused(f"only http(s) URLs are delegated: {arg}")
        index += 1
    if not urls:
        raise _Refused("curl needs an http(s) URL")
    return paths


# File and text tools: (allowed flags, combinable short-flag letters).
_FILE_TOOLS = {
    "ls": "laA1hRrtSdF", "cat": "n", "wc": "lcwm", "mkdir": "p", "touch": "", "cp": "Rrpf", "mv": "f",
    "rm": "rRf",
}
_TEXT_TOOLS = {"printf", "echo", "true", "pwd"}


def _allowed(argv: list[str], base_branch: str, ticket_branch: str) -> list[str]:
    """The host paths ``argv`` names, if it is on the allowlist; otherwise raise :class:`_Refused`."""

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
        # A link target is resolved from the link's directory, not from here.
        raise _Refused(f"{name} can make paths inside the worktree point outside it")
    if name == "git":
        return _git(args, base_branch, ticket_branch)
    if name == "adb":
        return _adb(args)
    if name == "xcrun":
        return _xcrun(args)
    if name == "curl":
        return _curl(args)
    if name in {"head", "tail"}:
        return _counted(args, name, "nc")
    if name in _FILE_TOOLS:
        return _short_flags(args, _FILE_TOOLS[name], name)
    if name == "sleep":
        if len(args) != 1 or not _NUMBER.fullmatch(args[0]):
            raise _Refused("sleep takes one number of seconds")
        return []
    if name in _TEXT_TOOLS:
        return []  # text only; redirect targets are still checked
    raise _Refused(f"{name} is not on Harbor's list of delegated programs")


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
    """Why Harbor will not hand these commands to the operator, or None when every check passes.

    ``ticket_branch`` is the ticket's own branch (``harbor/<ticket>``), the only
    branch ``git push`` may update; without it no push is delegated.
    """

    worktree = worktree.resolve()
    cwd = cwd.resolve()
    if not commands:
        return "the blocker names no commands"
    if len(commands) > MAX_COMMANDS:
        return f"the blocker names {len(commands)} commands; Harbor delegates at most {MAX_COMMANDS}"
    if not _inside(cwd, worktree):
        return f"the requested working directory {cwd} is outside the ticket worktree"
    roots = [worktree] + ([temp_dir.resolve()] if temp_dir is not None else [])
    touched: list[str] = []
    protected = list(protected)
    for command in commands:
        if len(command) > MAX_COMMAND_CHARS:
            return "a command is longer than Harbor delegates"
        if any(value and value in command for value in secrets):
            return "a command contains a credential value"
        what = _expansion(command)
        if what is not None:
            return f"{what} cannot be checked before it runs: {command}"
        try:
            segments = _segments(command)
        except ValueError as exc:
            return f"cannot check command {command!r}: {exc}"
        for words in segments:
            try:
                argv, targets = _split_redirects(words)
            except ValueError as exc:
                return f"cannot check command {command!r}: {exc}"
            if not argv:
                return f"cannot check command {command!r}: no program"
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0]):
                return f"a variable assignment in front of a command is not delegated: {command}"
            named = next((word for word in argv if _CREDENTIAL_NAME.fullmatch(word)), None)
            if named is not None:
                return f"a command names a credential variable: {named}"
            try:
                paths = _allowed(argv, base_branch, ticket_branch)
            except _Refused as exc:
                return str(exc)
            for word in [*targets, *paths]:
                if word in _DEVICES:
                    continue
                if "://" in word or word.startswith("file:"):
                    return f"only http(s) URLs are delegated: {word}"
                resolved = (cwd / word).resolve()  # follows symlinks
                inside = next((root for root in roots if _inside(resolved, root)), None)
                if inside is None:
                    return f"a command reaches outside the ticket worktree: {word}"
                if inside == worktree:
                    touched.append(str(resolved.relative_to(worktree)))
    hit = protected_hit(touched, protected)
    if hit is not None:
        return f"a command touches a protected path: {hit}"
    return None


__all__ = ["INDIRECT", "SHELLS", "command_refusal", "protected_hit"]

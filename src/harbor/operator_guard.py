"""Which permission-blocked commands Harbor will run for a builder, and how each one is parsed.

Harbor runs these itself (``harbor.permission_executor``) with no model and no
shell, so the allowlist is short and covers only what a sandboxed builder
cannot do: reach the project's remote, a device, a simulator or the web.

* One program per command, from: ``git`` (``status``, ``log``, ``rev-parse``,
  ``branch --show-current``, ``fetch origin [<branch>]`` and exactly
  ``push origin HEAD:refs/heads/harbor/<ticket>``), ``adb`` and
  ``xcrun simctl`` device commands, and ``curl`` GET requests to public hosts.
* No file tools (``ls``, ``cat``, ``cp``, ``rm`` ...), no redirects except
  ``adb exec-out screencap -p > FILE``, and no shell syntax. File work inside
  the worktree is something the builder can already do itself.
* A path names a file inside the worktree, never ``.git`` or a protected path.
  Harbor reads such an input, or writes such an output, itself, with
  descriptor-relative, no-follow opens (see ``harbor.permission_executor``);
  the command only ever sees a private copy.
* No credential value (or its encoded spellings), no word naming a credential
  variable, no environment printing, and never the GitHub CLI (#50).
"""

from __future__ import annotations

import fnmatch
import ipaddress
import os
import re
import shlex
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

MAX_COMMANDS = 10
MAX_COMMAND_CHARS = 2_000
# Each command Harbor runs is stopped, with its whole process group, after this long.
COMMAND_TIMEOUT_SECONDS = 300
# The only remote name a delegated fetch or push may spell; Harbor maps it to
# the project's configured URL, never to what the repository's config says.
REMOTE = "origin"

_SHELL_CHARS = set(";&|<()$`\n\r")
_FILE_TOOLS = {"ls", "cat", "head", "tail", "wc", "mkdir", "touch", "cp", "mv", "rm", "ln", "printf", "echo",
               "true", "pwd", "sleep", "tee", "find", "tar", "chmod", "dd", "install", "rsync"}
_CREDENTIAL_NAME = re.compile(r"[A-Z0-9_]*(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|ACCESS_KEY|PRIVATE_KEY|"
                              r"CREDENTIAL)[A-Z0-9_]*")
_NUMBER = re.compile(r"[0-9]{1,6}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/^~-]{0,199}")
_SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")
_DEVICE_PATH = re.compile(r"/(sdcard|storage/emulated/0|data/local/tmp)/[A-Za-z0-9._/-]{1,200}")
_PLAIN_WORD = re.compile(r"[A-Za-z0-9._@-]{1,200}")
_SIM_DEVICE = re.compile(r"booted|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
_HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z]([a-z0-9-]{0,61}[a-z0-9])?")
# Prefixes whose addresses can reach IPv4 (NAT64, 6to4, Teredo, IPv4-compatible): never public on their own.
_IPV6_TUNNELS = tuple(ipaddress.ip_network(net) for net in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16",
                                                             "2001::/32", "::/96"))


class _Refused(ValueError):
    """A command Harbor will not delegate; the message says why."""


@dataclass
class Plan:
    """One checked command: its argv, and the worktree files Harbor copies in or out for it."""

    argv: list[str]
    kind: str  # "git" | "adb" | "xcrun" | "curl"
    network: bool = False  # git fetch and push
    urls: list[str] = field(default_factory=list)
    # (argv index, worktree path): Harbor copies the file in and passes a private copy instead.
    inputs: list[tuple[int, str]] = field(default_factory=list)
    # (argv index or None for stdout, worktree path): the command writes a private file Harbor copies out.
    output: tuple[int | None, str] | None = None


def blocked_address(address: str) -> bool:
    """Loopback, link-local (cloud metadata), private, multicast, reserved, unspecified or a v4-reaching tunnel."""

    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in net for net in _IPV6_TUNNELS):
            return True
    return not ip.is_global or ip.is_multicast


def _flags(args: list[str], allowed: set[str], what: str) -> list[str]:
    words = []
    for arg in args:
        if arg.startswith("-"):
            if arg not in allowed:
                raise _Refused(f"{what} {arg} is not on Harbor's list of delegated flags")
        else:
            words.append(arg)
    return words


def _git(args: list[str], base_branch: str, ticket_branch: str) -> Plan:
    if not args or args[0].startswith("-"):
        raise _Refused("git options before the subcommand (such as -c) are not delegated")
    sub, rest = args[0], args[1:]
    plan = Plan(["git", *args], "git")
    if sub == "status" and not _flags(rest, {"-s", "--short", "-b", "--branch", "-sb", "--porcelain"}, "git status"):
        return plan
    if sub == "log":
        words, index = [], 0
        while index < len(rest):
            if rest[index] == "-n" and index + 1 < len(rest) and _NUMBER.fullmatch(rest[index + 1]):
                index += 2
                continue
            words.append(rest[index])
            index += 1
        for word in words:
            if word not in {"--oneline", "--decorate"} and not re.fullmatch(r"-[0-9]{1,6}", word) and (
                    not _REVISION.fullmatch(word) or ".." in word):
                raise _Refused(f"git log takes only --oneline, --decorate, -n N and plain revisions, not {word!r}")
        return plan
    if sub == "rev-parse" and rest and set(rest) <= {"HEAD", "--abbrev-ref", "--short", "--show-toplevel"}:
        return plan
    if sub == "branch" and rest == ["--show-current"]:
        return plan
    if sub == "fetch" and rest[:1] == [REMOTE] and (
            len(rest) == 1 or (len(rest) == 2 and _BRANCH.fullmatch(rest[1]) and ".." not in rest[1])):
        plan.network = True
        return plan
    if sub == "push":
        branch, base = ticket_branch.strip(), base_branch.strip() or "main"
        if not branch or branch in {base, f"refs/heads/{base}"} or not _BRANCH.fullmatch(branch) or ".." in branch:
            raise _Refused("git push needs the ticket's own branch, and it is unknown or is the base branch")
        if rest == [REMOTE, f"HEAD:refs/heads/{branch}"]:
            plan.network = True
            return plan
        raise _Refused(f"git push is delegated only as git push {REMOTE} HEAD:refs/heads/{branch}")
    raise _Refused(f"git {' '.join(args)[:60]} is not on Harbor's list of delegated git commands")


def _adb(args: list[str], redirect: str | None) -> Plan:
    plan = Plan(["adb", *args], "adb")
    index = 0
    while index < len(args) and args[index].startswith("-"):
        if args[index] == "-s" and index + 1 < len(args) and _SERIAL.fullmatch(args[index + 1]):
            index += 2
        elif args[index] in {"-d", "-e"}:
            index += 1
        else:
            raise _Refused(f"adb {args[index]} is not on Harbor's list of delegated flags")
    # ``at``: the argv index of the first word after the subcommand (argv[0] is "adb").
    sub, rest, at = (args[index] if index < len(args) else ""), args[index + 1:], index + 2
    device = lambda word: bool(_DEVICE_PATH.fullmatch(word)) and ".." not in word  # noqa: E731
    if sub == "exec-out" and rest == ["screencap", "-p"] and redirect:
        plan.output = (None, redirect)
        return plan
    if redirect:
        raise _Refused("only adb exec-out screencap -p may redirect its output to a file")
    if (sub == "devices" and rest in ([], ["-l"])) or (sub in {"get-state", "get-serialno", "wait-for-device"}
                                                       and not rest):
        return plan
    if sub == "logcat" and (rest == ["-d"] or (rest[:2] == ["-d", "-t"] and len(rest) == 3
                                                and _NUMBER.fullmatch(rest[2]))):
        return plan
    if sub == "shell":
        # The device re-parses these words with its own shell, so only plain words pass.
        if len(rest) == 3 and rest[:2] == ["screencap", "-p"] and device(rest[2]):
            return plan
        if rest[:1] == ["input"] and len(rest) >= 3:
            action, values = rest[1], rest[2:]
            if ((action in {"tap", "swipe"} and len(values) <= 5 and all(_NUMBER.fullmatch(v) for v in values))
                    or (action == "keyevent" and len(values) == 1 and re.fullmatch(r"[A-Z0-9_]{1,40}", values[0]))
                    or (action == "text" and len(values) == 1 and _PLAIN_WORD.fullmatch(values[0]))):
                return plan
        raise _Refused("adb shell is delegated only for screencap -p <device path> and input tap/swipe/keyevent/text")
    if sub == "pull" and len(rest) == 2 and device(rest[0]):
        plan.output = (at + 1, rest[1])
        return plan
    if sub == "push" and len(rest) == 2 and device(rest[1]):
        plan.inputs.append((at, rest[0]))
        return plan
    if sub == "install":
        words = _flags(rest, {"-r", "-t", "-d"}, "adb install")
        if len(words) == 1 and words[0].endswith(".apk"):
            plan.inputs.append((at + rest.index(words[0]), words[0]))
            return plan
    raise _Refused(f"adb {sub} is not delegated in this form")


def _xcrun(args: list[str]) -> Plan:
    plan = Plan(["xcrun", *args], "xcrun")
    rest = args[1:] if args[:1] == ["simctl"] else None
    if rest and rest[0] == "list":
        words = _flags(rest[1:], {"-j", "--json"}, "xcrun simctl list")
        if len(words) <= 2 and set(words) <= {"devices", "runtimes", "devicetypes", "available", "booted"}:
            return plan
    if rest and len(rest) in {4, 5} and rest[0] == "io" and _SIM_DEVICE.fullmatch(rest[1]) \
            and rest[2] == "screenshot" and (len(rest) == 4 or rest[3] in {"--type=png", "--type=jpeg"}) \
            and not rest[-1].startswith("-"):
        plan.output = (len(args), rest[-1])
        return plan
    raise _Refused("xcrun is delegated only for simctl list and simctl io <device> screenshot <path>")


_CURL_SWITCHES = {"--fail", "--silent", "--show-error", "--head", "--include", "--compressed"}
_CURL_VALUED = {"-o": "path", "--output": "path", "-w": "format", "--write-out": "format", "-m": "number",
                "--max-time": "number", "--retry": "number", "--connect-timeout": "number"}


def _url(value: str) -> str:
    parts = urlsplit(value)
    host = parts.hostname or ""
    try:
        port = parts.port
    except ValueError as exc:
        raise _Refused(f"bad port in {value}") from exc
    canonical = host if port is None else f"{host}:{port}"
    # Exactly one spelling of the host: lowercase ASCII name, no trailing dot, no
    # numeric forms (0x7f000001, 127.1), no user info, canonical port.
    if (parts.scheme not in {"http", "https"} or parts.netloc != canonical or not _HOST.fullmatch(host)
            or any(char in value for char in "[]{}\\")):
        raise _Refused(f"only plain http(s) URLs with a lowercase host name are delegated: {value}")
    if host == "localhost" or host.endswith(".localhost"):
        raise _Refused(f"curl to {host} is not delegated")
    return value


def _curl(args: list[str]) -> Plan:
    plan = Plan(["curl", *args], "curl")
    index = 0
    while index < len(args):
        arg = args[index]
        name, value = (arg.split("=", 1) if arg.startswith("--") and "=" in arg else (arg, None))
        if name in _CURL_VALUED:
            if value is None:
                if index + 1 >= len(args):
                    raise _Refused(f"curl {name} needs a value")
                index += 1
                value = args[index]
                at = index + 1  # argv index (argv[0] is "curl")
            else:
                raise _Refused(f"write curl {name} VALUE as two words")
            kind = _CURL_VALUED[name]
            if kind == "path":
                if plan.output is not None:
                    raise _Refused("curl may write one output file")
                plan.output = (at, value)
            elif kind == "number" and not _NUMBER.fullmatch(value):
                raise _Refused(f"curl {name} needs a number")
            elif kind == "format" and ("%output" in value
                                       or not re.fullmatch(r"[^%@]*(%\{[a-z_]+\}[^%@]*)*", value)):
                raise _Refused("curl -w may only print text and %{variables}")
        elif not (arg in _CURL_SWITCHES or re.fullmatch(r"-[sSfIi]+", arg)):
            if arg.startswith("-"):
                raise _Refused(f"curl {arg} is not on Harbor's list of delegated flags (GET only, no redirects)")
            plan.urls.append(_url(arg))
        index += 1
    if not plan.urls:
        raise _Refused("curl needs an http(s) URL")
    return plan


def plan_command(command: str, *, base_branch: str = "main", ticket_branch: str = "",
                 secrets: Sequence[str] = ()) -> Plan:
    """Parse and check one command; raise ValueError with the reason when Harbor will not run it."""

    if len(command) > MAX_COMMAND_CHARS:
        raise _Refused("a command is longer than Harbor delegates")
    if any(value and value in command for value in secrets):
        raise _Refused("a command contains a credential value")
    if secrets:
        from harbor.permission_delegation import redact  # also its reversed, hex and base64 spellings
        if redact(command, secrets) != command:
            raise _Refused("a command contains an encoded credential value")
    if _SHELL_CHARS & set(command):
        raise _Refused("Harbor runs one program per command with no shell: no ; & | < ( ) $ ` or line breaks")
    try:
        words = shlex.split(command)
    except ValueError as exc:
        raise _Refused(f"cannot parse {command!r}: {exc}") from exc
    if words and words[0] in _FILE_TOOLS:
        raise _Refused(f"{words[0]}: file work inside the worktree is the builder's own; Harbor delegates no file "
                       "tools (only git, adb, xcrun simctl and curl)")
    redirect = None
    if ">" in words:
        if words.count(">") != 1 or words.index(">") != len(words) - 2:
            raise _Refused("only a final `> FILE` is allowed, for adb exec-out screencap -p")
        redirect, words = words[-1], words[:-2]
    if not words or any(">" in word for word in words):
        raise _Refused("no program, or a redirect Harbor does not delegate")
    program, args = words[0], words[1:]
    named = next((word for word in words if _CREDENTIAL_NAME.fullmatch(word)), None)
    if named is not None:
        raise _Refused(f"a command names a credential variable: {named}")
    if program in {"printenv", "env", "set", "export"}:
        raise _Refused(f"{program} prints or changes the environment, which holds credentials")
    if "/" in program or "=" in program:
        raise _Refused(f"{program}: Harbor runs programs by name from its allowlist, never a path or assignment")
    if re.fullmatch(r"gh(\.exe)?", program):
        raise _Refused("Harbor never runs the GitHub CLI; use the exact GitHub helper command Harbor gave you")
    if program == "adb":
        return _adb(args, redirect)
    if redirect:
        raise _Refused("only adb exec-out screencap -p may redirect its output to a file")
    if program == "git":
        return _git(args, base_branch, ticket_branch)
    if program == "xcrun":
        return _xcrun(args)
    if program == "curl":
        return _curl(args)
    raise _Refused(f"{program} is not on Harbor's list of delegated programs (git, adb, xcrun simctl, curl)")


def worktree_path(word: str, cwd: Path, worktree: Path) -> str:
    """``word`` as a path relative to the worktree, checked lexically: inside it, and never ``.git``."""

    if "://" in word or word.startswith("file:"):
        raise _Refused(f"not a worktree path: {word}")
    relative = os.path.relpath(os.path.normpath(cwd / word), worktree)
    parts = PurePosixPath(relative).parts
    if relative.startswith("..") or os.path.isabs(relative) or not parts or parts == (".",):
        raise _Refused(f"a command reaches outside the ticket worktree: {word}")
    if any(part.casefold() == ".git" for part in parts):
        raise _Refused(f"a command may not touch the worktree's git metadata: {word}")
    return relative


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
        path = path.strip("/").lstrip("./")
        for pattern in patterns:
            prefix = _static_prefix(pattern)
            if (fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(path, pattern.rstrip("/*") or pattern)
                    or (prefix and (path == prefix or path.startswith(prefix + "/") or prefix.startswith(path + "/")))):
                return path
    return None


def command_refusal(commands: Sequence[str], cwd: Path, worktree: Path, *, protected: Iterable[str] = (),
                    secrets: Sequence[str] = (), base_branch: str = "main", ticket_branch: str = "") -> str | None:
    """Why Harbor will not run these commands for the builder, or None when every check passes.

    ``ticket_branch`` is the ticket's own branch (``harbor/<ticket>``), the only
    branch ``git push`` may update; without it no push is delegated.
    """

    worktree, cwd = worktree.resolve(), Path(os.path.normpath(cwd))
    if not commands:
        return "the blocker names no commands"
    if len(commands) > MAX_COMMANDS:
        return f"the blocker names {len(commands)} commands; Harbor delegates at most {MAX_COMMANDS}"
    if cwd != worktree and not str(cwd).startswith(str(worktree) + os.sep):
        return f"the requested working directory {cwd} is outside the ticket worktree"
    touched = []
    try:
        for command in commands:
            plan = plan_command(command, base_branch=base_branch, ticket_branch=ticket_branch, secrets=secrets)
            words = [word for _, word in plan.inputs] + ([plan.output[1]] if plan.output else [])
            touched += [worktree_path(word, cwd, worktree) for word in words]
    except ValueError as exc:
        return str(exc)
    hit = protected_hit(touched, list(protected))
    return None if hit is None else f"a command touches a protected path: {hit}"


__all__ = ["COMMAND_TIMEOUT_SECONDS", "MAX_COMMANDS", "MAX_COMMAND_CHARS", "Plan", "REMOTE", "blocked_address",
           "command_refusal", "plan_command", "protected_hit", "worktree_path"]

"""The allowlist of permission-blocked commands Harbor runs itself, parsed into a :class:`Plan`.

It allows ``git fetch``/``push`` to the project, and adb and ``xcrun simctl``
device commands. It refuses file tools and shell syntax. Paths must be inside
the worktree, and never ``.git`` or a protected path.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

MAX_COMMANDS = 10
MAX_COMMAND_CHARS = 2_000
COMMAND_TIMEOUT_SECONDS = 300  # then Harbor kills the command's whole process group
REMOTE = "origin"  # the only remote a fetch or push may name; Harbor maps it to the project's configured URL

_SHELL_CHARS = set(";&|<()$`\n\r")
_FILE_TOOLS = {"ls", "cat", "head", "tail", "wc", "mkdir", "touch", "cp", "mv", "rm", "ln", "printf", "echo",
               "true", "pwd", "sleep", "tee", "find", "tar", "chmod", "dd", "install", "rsync"}
_CREDENTIAL_NAME = re.compile(r"[A-Z0-9_]*(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|ACCESS_KEY|PRIVATE_KEY|"
                              r"CREDENTIAL)[A-Z0-9_]*")
_NUMBER = re.compile(r"[0-9]{1,6}")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,99}")
_DEVICE_PATH = re.compile(r"/(sdcard|storage/emulated/0|data/local/tmp)/[A-Za-z0-9._/-]{1,200}")
_PLAIN_WORD = re.compile(r"[A-Za-z0-9._@-]{1,200}")
_SIM_DEVICE = re.compile(r"booted|[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")



class _Refused(ValueError):  # a command Harbor will not delegate; the message says why
    pass


@dataclass
class Plan:
    """One checked command: its argv, and the worktree files Harbor copies in or out for it."""

    argv: list[str]
    kind: str  # "git" | "adb" | "xcrun"
    network: bool = False  # git (fetch and push only)
    # (argv index or None for stdout, worktree path): the command writes a private file Harbor copies out.
    output: tuple[int | None, str] | None = None


def _git(args: list[str], base_branch: str, ticket_branch: str) -> Plan:
    plan = Plan(["git", *args], "git", network=True)
    if args[:2] == ["fetch", REMOTE] and (len(args) == 2 or (len(args) == 3 and _BRANCH.fullmatch(args[2])
                                                              and ".." not in args[2])):
        return plan
    branch, base = ticket_branch.strip(), base_branch.strip() or "main"
    if args[:1] == ["push"]:
        if not branch or branch in {base, f"refs/heads/{base}"} or not _BRANCH.fullmatch(branch) or ".." in branch:
            raise _Refused("git push needs the ticket's own branch, and it is unknown or is the base branch")
        if args[1:] == [REMOTE, f"HEAD:refs/heads/{branch}"]:
            return plan
    raise _Refused(f"git is delegated only as git fetch {REMOTE} [<branch>] and git push {REMOTE} "
                   f"HEAD:refs/heads/{branch or 'harbor/<ticket>'}; run local git yourself")


def _adb(args: list[str], redirect: str | None) -> Plan:
    plan = Plan(["adb", *args], "adb")
    index = 0
    while index < len(args) and args[index].startswith("-"):
        serial = args[index + 1] if index + 1 < len(args) else ""
        if not (args[index] in {"-d", "-e"} or (args[index] == "-s" and _SERIAL.fullmatch(serial))):
            raise _Refused(f"adb {args[index]} is not on Harbor's list of delegated flags")
        index += 2 if args[index] == "-s" else 1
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
    raise _Refused(f"adb {sub} is not delegated in this form")


def _xcrun(args: list[str]) -> Plan:
    plan = Plan(["xcrun", *args], "xcrun")
    rest = args[1:] if args[:1] == ["simctl"] else None
    if rest and rest[0] == "list" and len(rest) <= 4 and set(rest[1:]) <= {"devices", "runtimes", "available",
                                                                           "booted", "-j", "--json"}:
        return plan
    if rest and len(rest) in {4, 5} and rest[0] == "io" and _SIM_DEVICE.fullmatch(rest[1]) \
            and rest[2] == "screenshot" and (len(rest) == 4 or rest[3] in {"--type=png", "--type=jpeg"}) \
            and not rest[-1].startswith("-"):
        plan.output = (len(args), rest[-1])
        return plan
    raise _Refused("xcrun is delegated only for simctl list and simctl io <device> screenshot <path>")


def plan_command(command: str, *, base_branch: str = "main", ticket_branch: str = "",
                 secrets: Sequence[str] = ()) -> Plan:
    """Parse and check one command; raise ValueError with the reason when Harbor will not run it."""

    if len(command) > MAX_COMMAND_CHARS:
        raise _Refused("a command is longer than Harbor delegates")
    if any(value and value in command for value in secrets):
        raise _Refused("a command contains a credential value")
    from harbor.permission_delegation import redact  # also its reversed, hex and base64 spellings
    if secrets and redact(command, secrets) != command:
        raise _Refused("a command contains an encoded credential value")
    if _SHELL_CHARS & set(command):
        raise _Refused("Harbor runs one program per command with no shell: no ; & | < ( ) $ ` or line breaks")
    try:
        words = shlex.split(command)
    except ValueError as exc:
        raise _Refused(f"cannot parse the command: {exc}") from exc
    joined = " ".join(words)  # a token split by quotes ("ghp_a""bc") is whole again here
    if secrets and (any(value and value in joined for value in secrets) or redact(joined, secrets) != joined):
        raise _Refused("a command contains a credential value")
    if words and words[0] in _FILE_TOOLS:
        raise _Refused(f"{words[0]}: file work inside the worktree is the builder's own; Harbor delegates no file "
                       "tools (only git, adb and xcrun simctl)")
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
    raise _Refused(f"{program} is not on Harbor's list of delegated programs (git, adb and xcrun simctl; for web hosts use [builder] allowed_domains)")


def worktree_path(word: str, cwd: Path, worktree: Path) -> str:
    """``word`` as a path relative to the worktree, checked lexically: inside it, and never ``.git``."""

    relative = os.path.relpath(os.path.normpath(cwd / word), worktree)
    parts = PurePosixPath(relative).parts
    if relative.startswith("..") or os.path.isabs(relative) or not parts or parts == (".",):
        raise _Refused(f"a command reaches outside the ticket worktree: {word}")
    if any(part.casefold() == ".git" for part in parts):
        raise _Refused(f"a command may not touch the worktree's git metadata: {word}")
    return relative


def command_refusal(commands: Sequence[str], cwd: Path, worktree: Path, *, protected: Iterable[str] = (),
                    secrets: Sequence[str] = (), base_branch: str = "main", ticket_branch: str = "") -> str | None:
    """Why Harbor will not run these commands, or None; ``ticket_branch`` is the only branch a push may update."""

    worktree, cwd = worktree.resolve(), Path(os.path.normpath(cwd))
    if not 0 < len(commands) <= MAX_COMMANDS:
        return f"the blocker names {len(commands)} commands; Harbor delegates 1 to {MAX_COMMANDS}"
    if cwd != worktree and not str(cwd).startswith(str(worktree) + os.sep):
        return f"the requested working directory {cwd} is outside the ticket worktree"
    touched = []
    try:
        for command in commands:
            plan = plan_command(command, base_branch=base_branch, ticket_branch=ticket_branch, secrets=secrets)
            if plan.output:
                touched.append(worktree_path(plan.output[1], cwd, worktree))
    except ValueError as exc:
        return str(exc)
    from harbor.unblock import touches_protected_paths
    probe = worktree.parent / worktree.name.swapcase()
    if probe != worktree and probe.exists() and os.path.samefile(probe, worktree):  # case-insensitive filesystem
        touched, protected = [path.casefold() for path in touched], [path.casefold() for path in protected]
    if touches_protected_paths({"paths": touched}, protected_paths=protected):
        return f"a command touches a protected path: {', '.join(touched)}"
    return None


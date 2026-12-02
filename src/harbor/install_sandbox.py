"""Harbor's own macOS sandbox for the dependency installs it runs outside the builder sandbox.

An install runs code the worktree chooses: lifecycle scripts and whatever they
call, ``.pnpmfile.cjs``, ``.npmrc`` settings such as ``git=`` and
``node-options=``, packages fetched from a registry the worktree names. The
builder can edit all of it, and hashing inputs cannot establish that the code
which runs was reviewed. So Harbor does not try to decide whether the code is
safe. It runs every install it starts (at worktree creation and before each
builder turn) under a ``sandbox-exec`` profile generated per run, in which the
install's code cannot reach anything valuable, whatever it runs:

* **writes** only to the worktree (never its ``.git`` file or the repository's
  git directory), a package cache private to that worktree (``worktree_cache``;
  browser and binary downloads too) and a private ``TMPDIR``; never another
  worktree's cache, nor the operator's ``~/Library/Caches`` or ``~/.cache``;
* **reads** only from an allowlist: the worktree, the caches, system and
  developer-tool paths, the directories on ``PATH`` and known version-manager
  roots under ``$HOME``. The rest of ``$HOME`` is unreadable; credential
  locations, the operator's main checkout and Harbor's own code, ledger and
  virtualenv stay denied even inside an allowed path. ``stat`` works everywhere;
* **IPC**: the profile starts from ``(deny default)`` and imports ``system.sb``,
  which grants more Mach services than ``MACH_SERVICES`` (``notifyutil`` works).
  Explicitly denied: the keychain (``securityd``), LaunchServices (``open``),
  Apple Events (``osascript``), launchd job submission, unix-domain sockets
  except DNS (no ssh agent, no Docker), information about processes outside
  the sandbox (``launchctl print``, other processes' command lines), host
  network state (``net.inet*`` sysctls), IOKit, and listening sockets;
* **devices**: ``/dev/null``, ``/dev/zero``, the random devices, ``/dev/fd``
  and the install's own ``/dev/tty``; never ``/dev/ttys*`` (a terminal);
* **network**: outbound TCP to any host except loopback (LAN, link-local and
  ``169.254.169.254`` included). ``sandbox-exec`` cannot filter by host
  name, so whatever the install can read (the worktree, the allowed paths, the
  allowlisted environment, including registry tokens) can be sent anywhere.

Package caches are Harbor's own (``~/.harbor/install-cache``), never the
operator's ``~/.npm`` or pnpm store: an install may write its cache, and a
cache the operator's own tools read later outside any sandbox would be a way
out.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Sequence

SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Relative to $HOME. Read and write are both denied.
CREDENTIAL_PATHS = (
    ".ssh", ".gnupg", ".config/gh", ".config/git/credentials", ".git-credentials", ".netrc", ".npmrc", ".yarnrc",
    ".yarnrc.yml", ".pypirc", ".docker", ".kube", ".aws", ".azure", ".config/gcloud", ".config/op", ".harbor",
    ".codex", ".claude", ".claude.json", ".config/claude", ".anthropic", ".config/hub", ".gitconfig",
    ".cargo/credentials", ".cargo/credentials.toml", ".local/share/uv/credentials", ".config/uv/credentials",
    ".config/git", "Library/Keychains", "Library/Application Support/Claude",
    "Library/Application Support/com.apple.TCC", "Library/Cookies",
)
# Prefix matches under $HOME (".claude*" covers .claude, .claude.json, .claude-mem, ...).
CREDENTIAL_PREFIXES = (".claude", ".codex", ".harbor")
# System and toolchain locations an install may read (realpaths). Everything
# else, including all of $HOME except the toolchain roots below, is unreadable.
SYSTEM_READ_PATHS = (
    "/System", "/usr", "/bin", "/sbin", "/nix/store", "/nix/var/nix/profiles", "/dev/fd", "/private/etc",
    "/private/var/db/timezone",
    "/private/var/db/dyld", "/private/var/select", "/Library/Developer", "/Library/Frameworks", "/Library/Apple",
    "/Library/Java", "/Applications/Xcode.app",
)
# Credential file names denied wherever they are, except inside the worktree
# and the install's own cache (re-allowed after the deny).
CREDENTIAL_FILE_PATTERNS = (
    r"/credentials(\.(toml|json|ya?ml|ini|cfg|xml))?$", r"/\.netrc$", r"/\.pypirc$", r"/\.git-credentials$",
    # Package managers' own global config, which holds registry tokens: a
    # toolchain's etc/npmrc, pip.conf in a Python install, .yarnrc, bunfig.toml.
    r"/\.?npmrc$", r"/pip\.(conf|ini)$", r"/\.yarnrc(\.ya?ml)?$", r"/\.?bunfig\.toml$", r"/auth\.toml$",
    # Dotenv files outside the worktree (a PATH directory, a toolchain prefix).
    r"/\.env(\.[^/]*)?$",
)
# Under /opt (Homebrew, MacPorts) only toolchain subdirectories are readable,
# never etc (global npmrc, service config) or var (databases, logs).
OPT_TOOLCHAIN_DIRS = ("bin", "sbin", "Cellar", "Caskroom", "opt", "lib", "libexec", "include", "share", "Frameworks")
# A prefix's etc and var stay closed under /usr/local too; only TLS certificates are re-allowed there.
DENIED_PREFIX_DIRS = ("/usr/local/etc", "/usr/local/var")
CERTIFICATE_DIRS = r"^/(opt/[^/]+|usr/local)/etc/(openssl[^/]*|ca-certificates)(/|$)"
# Devices an install may open. Not /dev/ttys*: those are the operator's terminals.
DEVICE_LITERALS = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom", "/dev/tty", "/dev/dtracehelper")
# Single files and the top-level symlinks path resolution walks through.
SYSTEM_READ_LITERALS = (
    "/", "/etc", "/var", "/tmp", "/private/var/run/resolv.conf",
    # xcrun (the /usr/bin/python3, clang and make shims node-gyp uses) checks
    # the selected Xcode and its license acceptance here.
    "/private/var/db/xcode_select_link", "/Library/Preferences/com.apple.dt.Xcode.plist",
)
# Node, Python and package-manager installs under $HOME (relative). Version
# managers and standalone package managers live here; no credentials do.
HOME_TOOLCHAINS = (
    ".nvm/versions", ".nvm/nvm.sh", ".volta/bin", ".volta/tools", ".asdf/installs", ".asdf/shims",
    ".local/share/mise/installs", ".local/share/mise/shims", ".local/share/fnm", "Library/Application Support/fnm",
    ".fnm", ".local/share/uv/python", ".local/share/pnpm", "Library/pnpm", ".local/bin", ".bun/bin",
    ".deno/bin", ".pyenv/versions", ".pyenv/shims", ".rye/py", ".cargo/bin", ".rustup/toolchains",
)
# Tools that download binaries outside the package manager's cache. Each is
# pointed at a private per-worktree directory under Harbor's install cache
# (tool_cache_environment), never the operator's ~/Library/Caches or ~/.cache:
# a browser, Cypress.app or node-gyp header there is run later, unsandboxed.
TOOL_CACHE_VARIABLES = {
    "PLAYWRIGHT_BROWSERS_PATH": "ms-playwright", "CYPRESS_CACHE_FOLDER": "Cypress", "ELECTRON_CACHE": "electron",
    "electron_config_cache": "electron-builder", "PUPPETEER_CACHE_DIR": "puppeteer",
}
# Mach services Harbor allows: logging, notifications, user and DNS lookups,
# network configuration, and TLS trust evaluation. Not a complete allowlist:
# the imported system.sb grants others; DENIED_MACH_SERVICES are refused anyway.
MACH_SERVICES = (
    "com.apple.system.notification_center", "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.opendirectoryd.membership", "com.apple.system.logger", "com.apple.logd",
    "com.apple.diagnosticd", "com.apple.dnssd.service", "com.apple.SystemConfiguration.configd",
    "com.apple.SystemConfiguration.DNSConfiguration", "com.apple.trustd", "com.apple.trustd.agent",
    "com.apple.cfprefsd.daemon", "com.apple.cfprefsd.agent", "com.apple.FSEvents",
)
# Denied even if an imported system profile allows them: Apple Events, LaunchServices, the keychain.
DENIED_MACH_SERVICES = (
    "com.apple.coreservices.appleevents", "com.apple.CoreServices.coreservicesd",
    "com.apple.coreservices.launchservicesd", "com.apple.lsd.mapdb", "com.apple.lsd.modifydb",
    "com.apple.SecurityServer", "com.apple.securityd", "com.apple.security.agent",
    "com.apple.security.authhost", "com.apple.windowserver.active",
)
# Unix-domain sockets an install may connect to: DNS only.
UNIX_SOCKETS = ("/private/var/run/mDNSResponder",)


def available() -> bool:
    """Whether this host can run Harbor's install sandbox (macOS with ``sandbox-exec``)."""

    return sys.platform == "darwin" and os.access(SANDBOX_EXEC, os.X_OK)


def harbor_home() -> Path:
    return Path.home() / ".harbor"


def cache_root() -> Path:
    """The root of Harbor's install caches; each worktree gets its own directory under it (``worktree_cache``)."""

    return harbor_home() / "install-cache"


def cache_environment(root: Path | None = None) -> dict[str, str]:
    """Environment pointing every package manager at Harbor's private caches."""

    root = root or cache_root()
    return {
        "npm_config_cache": str(root / "npm"),
        "npm_config_store_dir": str(root / "pnpm-store"),
        "npm_config_devdir": str(root / "node-gyp"),
        "XDG_CACHE_HOME": str(root / "xdg-cache"),
        "UV_CACHE_DIR": str(root / "uv"),
        "YARN_CACHE_FOLDER": str(root / "yarn"),
        "BUN_INSTALL_CACHE_DIR": str(root / "bun"),
        "PIP_CACHE_DIR": str(root / "pip"),
        "COREPACK_HOME": str(root / "corepack"),
    }


def worktree_cache(root: Path, worktree: str | Path) -> Path:
    """The cache directory private to ``worktree`` under ``root``.

    Every install writes its caches (npm, pnpm, uv, corepack and the rest).
    A cache another worktree's install reads later would let one ticket's
    builder plant code in another's install, so no two worktrees share one.
    """

    import hashlib

    key = hashlib.sha256(os.path.realpath(str(worktree)).encode("utf-8")).hexdigest()[:16]
    return Path(root) / "worktrees" / key


def tool_cache_environment(root: Path, worktree: str | Path) -> dict[str, str]:
    """``TOOL_CACHE_VARIABLES`` pointed at ``worktree``'s private cache under ``root``."""

    base = worktree_cache(root, worktree) / "tools"
    return {name: str(base / folder) for name, folder in TOOL_CACHE_VARIABLES.items()}


def toolchain_paths(home: str | Path, path_variable: str) -> tuple[str, ...]:
    """Toolchain directories an install may read: ``HOME_TOOLCHAINS`` and the ``PATH`` directories.

    Outside ``$HOME``, a ``PATH`` entry ``<prefix>/bin`` also allows ``<prefix>``
    (``lib/node_modules`` and the like). Under ``$HOME`` only the exact entry is
    allowed, never its parent: ``~/.cargo/bin`` must not open
    ``~/.cargo/credentials.toml``, nor ``~/.local/bin`` open ``~/.local/share``.
    Toolchain directories an install needs there are listed in ``HOME_TOOLCHAINS``.
    Nothing that is ``$HOME`` itself, or contains it, is allowed.
    """

    real_home = _real(home)
    found: list[str] = [str(Path(real_home) / name) for name in HOME_TOOLCHAINS]
    for entry in path_variable.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        for candidate in {_real(entry), os.path.normpath(entry)}:
            options = [candidate]
            under_home = candidate.startswith(real_home.rstrip("/") + "/")
            if os.path.basename(candidate) == "bin" and not under_home:
                options.append(os.path.dirname(candidate))
            for option in options:
                if option in ("/", "") or real_home == option or real_home.startswith(option.rstrip("/") + "/"):
                    continue
                if option != candidate:
                    # The prefix above a bin: only its toolchain subdirectories, never etc or var.
                    found.extend(os.path.join(option, name) for name in OPT_TOOLCHAIN_DIRS)
                    continue
                found.append(option)
    return tuple(dict.fromkeys(found))


def _without_userinfo(url: str) -> str:
    """``url`` without ``user:password@``."""

    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    if "@" not in parts.netloc:
        return url
    return urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[1]))


def _real(path: str | Path) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def _quote(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _subpaths(paths: Iterable[str | Path]) -> str:
    return " ".join(f"(subpath {_quote(_real(path))})" for path in dict.fromkeys(str(p) for p in paths if p))


@dataclass
class Profile:
    """One install's sandbox: the paths it may write and the ones it may not read."""

    worktree: Path
    tmpdir: Path
    home: Path
    git_dirs: tuple[Path, ...] = ()
    denied: tuple[Path, ...] = ()
    caches: tuple[Path, ...] = ()
    extra_writable: tuple[Path, ...] = field(default=())
    readable: tuple[str | Path, ...] = ()
    readable_files: tuple[str | Path, ...] = ()

    def render(self) -> str:
        home = _real(self.home)
        worktree = _real(self.worktree)
        writable = [worktree, self.tmpdir, *self.caches, *self.extra_writable]
        literals = " ".join(f"(literal {_quote(path)})" for path in (
            *SYSTEM_READ_LITERALS, *DEVICE_LITERALS, *(_real(item) for item in self.readable_files)))
        opt = f'(regex #"^/opt/[^/]+/({"|".join(OPT_TOOLCHAIN_DIRS)})(/|$)")'
        prefix_dirs = _subpaths(DENIED_PREFIX_DIRS)
        # Credential files inside any allowed root (a toolchain directory, /opt).
        named = " ".join(f'(regex #"{pattern}")' for pattern in CREDENTIAL_FILE_PATTERNS)
        credentials = [Path(home) / name for name in CREDENTIAL_PATHS] + list(self.denied)
        prefixes = " ".join(f"(regex #\"^{_regex(home + '/' + prefix)}\")" for prefix in CREDENTIAL_PREFIXES)
        git = [Path(worktree) / ".git", *self.git_dirs]
        services = " ".join(f"(global-name {_quote(name)})" for name in MACH_SERVICES)
        sockets = " ".join(f"(remote unix-socket (path-literal {_quote(path)}))" for path in UNIX_SOCKETS)
        return "\n".join((
            "(version 1)",
            "(deny default)",
            '(import "system.sb")',
            "(allow process-fork process-exec*)",
            "(allow signal (target same-sandbox))",
            # No information about processes outside the sandbox: their command lines
            # (KERN_PROCARGS2), and launchd's job details (`launchctl print`, which
            # includes every job's EnvironmentVariables).
            "(deny process-info*)",
            "(allow process-info* (target same-sandbox))",
            "(allow sysctl-read)",
            # kern.proc* (KERN_PROC, KERN_PROCARGS2) returns other processes' command lines.
            '(deny sysctl-read (sysctl-name-prefix "kern.proc"))',
            # Nor the host's network state (netstat: connections, routes, interfaces)
            # or its hardware registry (system_profiler, ioreg).
            # (Interfaces, net.route, stay readable: os.networkInterfaces() needs them.)
            '(deny sysctl-read (sysctl-name-prefix "net.inet") (sysctl-name-prefix "net.mptcp")'
            ' (sysctl-name-prefix "net.local") (sysctl-name-prefix "net.systm") (sysctl-name-prefix "net.link"))',
            "(deny iokit-open iokit-get-properties)",
            "(allow ipc-posix-shm* ipc-posix-sem*)",
            "(allow pseudo-tty)",
            f"(allow mach-lookup {services})",
            # TCP to any host (sandbox-exec cannot filter by host name); unix-domain
            # sockets only for DNS, through mDNSResponder.
            "(allow network-outbound (remote tcp))",
            # Not this host's own services (a local database, a debugging port, Docker's TCP socket).
            '(deny network-outbound (remote ip "localhost:*"))',
            # No listening sockets: an install must not squat a port (a dashboard or an
            # OAuth callback) that the operator's tools later connect to.
            "(deny network-bind network-inbound)",
            f"(allow network-outbound {sockets})",
            "(allow system-socket)",
            # Reads are an allowlist: system and toolchain paths only. stat() works
            # everywhere so paths resolve, but no other file's contents are readable.
            "(allow file-read-metadata)",
            f"(allow file-read* {literals} {opt} {_subpaths([*SYSTEM_READ_PATHS, *self.readable])})",
            # A prefix's etc and var stay closed, except its TLS certificates.
            f"(deny file-read* {prefix_dirs})",
            f'(allow file-read* (regex #"{CERTIFICATE_DIRS}"))',
            # Defence in depth: credentials, the checkout and Harbor stay denied even
            # if a toolchain path above contains them.
            f"(deny file-read* file-write* {_subpaths(credentials)} {prefixes} {named})",
            # npm's own built-in config file (lib/node_modules/npm/npmrc: prefix, not tokens).
            '(allow file-read* (regex #"/lib/node_modules/npm/npmrc$"))',
            # Writes only here. The worktree may sit inside ~/.harbor, so it is re-allowed after the deny.
            "(allow file-write-data (literal \"/dev/null\") (literal \"/dev/zero\") (literal \"/dev/dtracehelper\")"
            " (literal \"/dev/tty\") (regex #\"^/dev/fd/\"))",
            # Never another terminal, whatever an imported rule allows.
            '(deny file-read* file-write* (regex #"^/dev/(ttys|pty|tty[p-w])"))',
            f"(allow file-read* file-write* {_subpaths(writable)})",
            # Never git metadata: no hooks, config or refs, from anywhere.
            f"(deny file-read* file-write* {_subpaths(git)})",
            # No Apple Events: `tell application "Terminal" to do script` would run outside.
            "(deny appleevent-send)",
            f"(deny mach-lookup {' '.join(f'(global-name {_quote(name)})' for name in DENIED_MACH_SERVICES)})",
        )) + "\n"


def _regex(text: str) -> str:
    out = []
    for char in text:
        out.append("\\" + char if char in ".^$*+?()[]{}|\\/" else char)
    return "".join(out).replace('"', '\\"')


def denied_paths(repo: str | Path | None, extra: Iterable[str | Path] = ()) -> tuple[Path, ...]:
    """The operator's checkout, Harbor's own code, virtualenv and ledger, and ``extra``."""

    import harbor

    paths: list[Path] = [Path(harbor.__file__).resolve().parent, Path(sys.prefix)]
    if repo:
        paths.append(Path(repo))
    ledger = os.environ.get("HARBOR_DB_PATH")
    if ledger:
        paths.append(Path(ledger).expanduser().parent)
    paths.extend(Path(item) for item in extra)
    return tuple(paths)


@dataclass
class MacSandbox:
    """Runs a command under a per-run ``sandbox-exec`` profile (see the module docstring)."""

    repo: Path | None = None
    caches: Path | None = None
    name: str = "macOS sandbox-exec"

    def prepare(self, command: Sequence[str], worktree: Path, env: Mapping[str, str],
                git_dirs: Sequence[Path] = ()) -> tuple[list[str], dict[str, str], "Cleanup"]:
        cache = worktree_cache(self.caches or cache_root(), worktree)
        environment = dict(env)
        environment.update(cache_environment(cache))
        environment.update(tool_cache_environment(cache, worktree))
        for key in ("npm_config_cache", "npm_config_store_dir", "npm_config_devdir", "XDG_CACHE_HOME", "UV_CACHE_DIR",
                    "YARN_CACHE_FOLDER", "BUN_INSTALL_CACHE_DIR", "PIP_CACHE_DIR", "COREPACK_HOME"):
            Path(environment[key]).mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="harbor-install-"))
        # ~/.npmrc is unreadable in the sandbox (it may hold registry tokens): point
        # npm and pnpm at an empty user config instead of letting them fail on it.
        # It is new for every run, read-only, and outside every writable path, so
        # an install cannot plant settings (script-shell=) for a later one.
        userconfig = tmp.parent / (tmp.name + ".npmrc")
        # The global npmrc (a toolchain's etc/npmrc) may hold tokens too and is
        # unreadable in the sandbox: npm gets a second empty file (it refuses to
        # load one file as both).
        globalconfig = tmp.parent / (tmp.name + ".global-npmrc")
        for empty in (userconfig, globalconfig):
            empty.write_text("", encoding="utf-8")
            empty.chmod(0o444)
        environment["npm_config_userconfig"] = str(userconfig)
        environment["npm_config_globalconfig"] = str(globalconfig)
        # pip's config files (a Python install's pip.conf) are unreadable too.
        environment["PIP_CONFIG_FILE"] = os.devnull
        if environment.get("COREPACK_NPM_REGISTRY"):
            environment["COREPACK_NPM_REGISTRY"] = _without_userinfo(environment["COREPACK_NPM_REGISTRY"])
        environment["TMPDIR"] = str(tmp) + "/"
        home = Path(env.get("HOME") or Path.home())
        profile = Profile(worktree=worktree, tmpdir=tmp, home=home, git_dirs=tuple(git_dirs),
                          denied=denied_paths(self.repo), caches=(cache,),
                          readable=toolchain_paths(home, environment.get("PATH", "")), readable_files=(userconfig, globalconfig))
        path = tmp.parent / (tmp.name + ".sb")
        path.write_text(profile.render(), encoding="utf-8")
        return [SANDBOX_EXEC, "-f", str(path), *command], environment, Cleanup((tmp, path, userconfig, globalconfig))


@dataclass
class Cleanup:
    paths: tuple[Path, ...]

    def __call__(self) -> None:
        for path in self.paths:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)


def default_isolation(repo: str | Path | None = None) -> MacSandbox | None:
    """Harbor's install sandbox on this host, or None where there is none (Linux)."""

    return MacSandbox(repo=Path(repo) if repo else None) if available() else None


__all__ = ["CREDENTIAL_PATHS", "MacSandbox", "Profile", "available", "cache_environment", "cache_root",
           "default_isolation", "denied_paths", "tool_cache_environment", "toolchain_paths", "worktree_cache"]

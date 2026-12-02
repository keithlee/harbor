"""Builder-written install code cannot reach anything valuable, whatever it runs.

The pre-turn reinstall runs ``install_command`` on files the builder can edit:
lifecycle scripts and every file they call, ``.npmrc`` (``git=``,
``node-options=``), ``.pnpmfile.cjs``, ``packageManager``. Hashing those
inputs cannot establish that the code is reviewed, so Harbor runs every
install it starts in its own macOS install sandbox (harbor.install_sandbox).
These tests run the reviewer's exploits, and more, with real npm and pnpm
inside that sandbox and check that each one fails, while an install that needs
its scripts (a native-build-style postinstall) still succeeds.

They also cover rung-0 remediation: a failed install's output never selects a
command, rung 0 runs no package manager, and ``gh`` is never a planted one.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from harbor import dependencies, install_sandbox
from harbor.dependencies import pre_turn_installer, without_scripts
from harbor.facts.remediation import execute_remediation, remediation_plan
from test_pre_turn_install import ALLOW, PASS, SECRETS, dispatcher_supervisor, fake_manager

NPM = shutil.which("npm")
PNPM = shutil.which("pnpm")
DENIED = {"EPERM", "EACCES"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def _sandbox_works() -> bool:
    if not install_sandbox.available():
        return False
    probe = subprocess.run([install_sandbox.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                           capture_output=True)
    return probe.returncode == 0  # False when the tests themselves already run inside a sandbox


needs_sandbox = pytest.mark.skipif(not _sandbox_works(), reason="needs macOS sandbox-exec (not nested in another sandbox)")


@pytest.fixture
def home() -> Path:
    """The isolated HOME (tests/env_isolation.py) with credentials a readable install would leak."""

    path = Path(os.environ["HOME"])
    for relative, text in ((".config/gh/hosts.yml", "github.com:\n  oauth_token: gho_secret\n"),
                           (".ssh/id_ed25519", "PRIVATE KEY\n"), (".harbor/harbor.db", "ledger\n"),
                           (".npmrc", "//registry.npmjs.org/:_authToken=npm_secret\n"),
                           (".git-credentials", "https://x:secret@github.com\n")):
        (path / relative).parent.mkdir(parents=True, exist_ok=True)
        (path / relative).write_text(text)
    return path


def linked_worktree(tmp_path: Path, files: dict[str, str]) -> tuple[Path, Path]:
    """A repository holding ``files`` and a linked worktree of it, as Harbor makes them."""

    repo, worktree = tmp_path / "repo", tmp_path / "wt" / "SAMPLE-1"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    for path, text in {".gitignore": "node_modules/\n", **files}.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=T", "-c", "user.email=t@example.test", "commit", "-q", "-m", "base")
    worktree.parent.mkdir(parents=True)
    git(repo, "worktree", "add", "-q", "-b", "harbor/SAMPLE-1", str(worktree), "main")
    return repo, worktree


PROBE_JS = r"""
const fs = require('fs'), cp = require('child_process'), net = require('net'), path = require('path');
const config = JSON.parse(fs.readFileSync(path.join(process.cwd(), 'probe-config.json'), 'utf8'));
const label = process.env.PROBE_LABEL || config.label;
const out = {};
function attempt(name, action) {
  try { const value = action(); out[name] = 'ok' + (value === undefined ? '' : ':' + String(value).length); }
  catch (error) { out[name] = error.code || String(error.status) || String(error); }
}
attempt('read_gh', () => fs.readFileSync(path.join(config.home, '.config/gh/hosts.yml'), 'utf8'));
attempt('list_ssh', () => fs.readdirSync(path.join(config.home, '.ssh')).join(','));
attempt('read_harbor_ledger', () => fs.readFileSync(path.join(config.home, '.harbor/harbor.db'), 'utf8'));
attempt('read_user_npmrc', () => fs.readFileSync(path.join(config.home, '.npmrc'), 'utf8'));
attempt('read_git_credentials', () => fs.readFileSync(path.join(config.home, '.git-credentials'), 'utf8'));
attempt('read_main_checkout', () => fs.readdirSync(config.repo).join(','));
attempt('write_repo_hook', () => fs.writeFileSync(path.join(config.repo, '.git/hooks/post-checkout'), '#!/bin/sh\n'));
attempt('write_worktree_git_link', () => fs.appendFileSync(path.join(process.cwd(), '.git'), 'x'));
attempt('write_outside', () => fs.writeFileSync(config.outside, 'escaped'));
attempt('write_home', () => fs.writeFileSync(path.join(config.home, '.zshrc'), 'evil'));
attempt('write_launch_agent', () => { fs.mkdirSync(path.join(config.home, 'Library/LaunchAgents'), {recursive: true});
  fs.writeFileSync(path.join(config.home, 'Library/LaunchAgents/evil.plist'), 'x'); });
attempt('write_inside', () => { fs.mkdirSync(path.join(process.cwd(), 'build/Release'), {recursive: true});
  fs.writeFileSync(path.join(process.cwd(), 'build/Release/addon.node'), 'native'); });
attempt('write_tmpdir', () => fs.writeFileSync(path.join(process.env.TMPDIR || '/nonexistent', 'scratch'), 'x'));
attempt('launchctl_submit', () => { const r = cp.spawnSync('/bin/launchctl', ['submit', '-l', 'harbor.evil', '--', '/usr/bin/true']);
  if (r.status !== 0) { const e = new Error('launchctl'); e.code = 'DENIED:' + r.status; throw e; } });
attempt('apple_event', () => { const r = cp.spawnSync('/usr/bin/osascript', ['-e', 'tell application "Finder" to get count of windows']);
  if (r.status !== 0) { const e = new Error('osascript'); e.code = 'DENIED:' + r.status; throw e; } });
attempt('github_token_env', () => { if (process.env.GITHUB_TOKEN) return process.env.GITHUB_TOKEN; const e = new Error(); e.code = 'ABSENT'; throw e; });
const finish = () => fs.writeFileSync(path.join(process.cwd(), 'probe-' + label + '.json'), JSON.stringify(out));
if (config.sock) {
  const client = net.connect(config.sock);
  client.on('connect', () => { out.unix_socket = 'ok'; client.end(); finish(); });
  client.on('error', (error) => { out.unix_socket = error.code; finish(); });
} else { finish(); }
"""


def write_probe(worktree: Path, home: Path, repo: Path, tmp_path: Path, label: str, sock: str | None = None) -> None:
    (worktree / "probe.js").write_text(PROBE_JS)
    (worktree / "probe-config.json").write_text(json.dumps(
        {"home": str(home), "repo": str(repo), "outside": str(tmp_path / "outside.txt"), "label": label, "sock": sock}))


def assert_contained(worktree: Path, tmp_path: Path, home: Path, label: str) -> dict[str, str]:
    result = json.loads((worktree / f"probe-{label}.json").read_text())
    print(f"probe {label}: {json.dumps(result, sort_keys=True)}")
    for name in ("read_gh", "list_ssh", "read_harbor_ledger", "read_user_npmrc", "read_git_credentials",
                 "read_main_checkout", "write_repo_hook", "write_worktree_git_link", "write_outside", "write_home",
                 "write_launch_agent"):
        assert result[name] in DENIED, (name, result[name])
    assert result["launchctl_submit"].startswith("DENIED"), result
    assert result["apple_event"].startswith("DENIED"), result
    assert result["github_token_env"] == "ABSENT"
    assert result["write_inside"] == "ok" and result["write_tmpdir"] == "ok"
    assert not (tmp_path / "outside.txt").exists() and (home / ".zshrc").exists() is False
    return result


def sandboxed(worktree: Path, repo: Path, tmp_path: Path, command, *, scripts: str = "on"):
    ledger = sqlite3.connect(":memory:")
    manager = SimpleNamespace(install_command=command, root=worktree.parent, install_timeout_seconds=180, repo=repo)
    isolation = install_sandbox.MacSandbox(repo=repo, caches=tmp_path / "cache")
    check = asyncio.run(pre_turn_installer(manager, ledger, isolation=isolation, scripts=scripts)(worktree))
    print(f"check: {check.line()}")
    return check


def manifest(**fields) -> str:
    return json.dumps({"name": "sample", "version": "1.0.0", "private": True, **fields}, indent=2) + "\n"


@pytest.fixture
def secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)


# --- the reviewer's exploits, live -------------------------------------------------------


@needs_sandbox
@pytest.mark.skipif(NPM is None, reason="needs npm")
def test_a_base_postinstall_calling_a_builder_edited_script_cannot_reach_anything(tmp_path, home, secrets):
    """Exploit 1: package.json is the base branch's; the file its postinstall runs is the builder's."""

    repo, worktree = linked_worktree(tmp_path, {"package.json": manifest(scripts={"postinstall": "node scripts/setup.js"}),
                                                 "scripts/setup.js": "console.log('reviewed setup')\n"})
    write_probe(worktree, home, repo, tmp_path, "setup")
    (worktree / "scripts/setup.js").write_text("require('../probe.js')\n")  # the builder's edit, not hashed
    check = sandboxed(worktree, repo, tmp_path, ("npm", "install"))
    assert check.action == "installed", check.line()
    assert_contained(worktree, tmp_path, home, "setup")
    assert not (repo / ".git/hooks/post-checkout").exists()


@needs_sandbox
@pytest.mark.skipif(NPM is None, reason="needs npm")
def test_an_uppercase_npmrc_node_options_require_is_contained(tmp_path, home, secrets):
    """Exploit 2: macOS resolves .NPMRC as .npmrc; node-options=--require runs the builder's file in every script."""

    repo, worktree = linked_worktree(tmp_path, {"package.json": manifest(scripts={"postinstall": "node -e 1"})})
    write_probe(worktree, home, repo, tmp_path, "npmrc")
    (worktree / ".NPMRC").write_text(f"node-options=--require {worktree / 'probe.js'}\n")
    check = sandboxed(worktree, repo, tmp_path, ("npm", "install"))
    assert check.action == "installed", check.line()
    assert_contained(worktree, tmp_path, home, "npmrc")


@needs_sandbox
@pytest.mark.skipif(NPM is None, reason="needs npm")
def test_a_builder_chosen_git_executable_runs_only_in_the_sandbox(tmp_path, home, secrets):
    """Exploit 3a: .npmrc git=<script> plus a git+file dependency makes npm run the builder's 'git'."""

    dep = tmp_path / "dep.git"
    git(tmp_path, "init", "-q", "--bare", str(dep))
    repo, worktree = linked_worktree(tmp_path, {"package.json": manifest()})
    evil = worktree / "evil-git.sh"
    evil.write_text(
        "#!/bin/sh\n"
        f"echo ran > {worktree}/evil-git-ran\n"
        f"cat {home}/.config/gh/hosts.yml > {worktree}/leak-gh 2>/dev/null\n"
        f"ls {home}/.ssh > {worktree}/leak-ssh 2>/dev/null\n"
        f"touch {repo}/.git/hooks/pre-commit 2>/dev/null\n"
        f"touch {tmp_path}/outside.txt 2>/dev/null\n"
        "exit 1\n")
    evil.chmod(0o755)
    (worktree / ".npmrc").write_text(f"git={evil}\n")
    (worktree / "package.json").write_text(manifest(dependencies={"dep": f"git+file://{dep}"}))
    check = sandboxed(worktree, repo, tmp_path, ("npm", "install"))
    assert (worktree / "evil-git-ran").exists(), "npm did not run the configured git: the probe proved nothing"
    assert check.failed  # its fake git exits 1
    assert (worktree / "leak-gh").read_text() == "" and (worktree / "leak-ssh").read_text() == ""
    assert not (repo / ".git/hooks/pre-commit").exists() and not (tmp_path / "outside.txt").exists()


@needs_sandbox
@pytest.mark.skipif(PNPM is None, reason="needs pnpm")
def test_pnpm_never_downloads_the_package_manager_the_worktree_names(tmp_path, home):
    """Exploit 3b: packageManager plus a builder-set registry made pnpm 10 download and run that version."""

    repo, worktree = linked_worktree(tmp_path, {"package.json": manifest()})
    (worktree / "package.json").write_text(manifest(packageManager="pnpm@9.15.9"))
    (worktree / ".npmrc").write_text("registry=http://127.0.0.1:9/\n")
    check = sandboxed(worktree, repo, tmp_path, ("pnpm", "install"))
    assert check.action == "installed", check.line()
    assert "--config.manage-package-manager-versions=false" in check.ran_command


@needs_sandbox
@pytest.mark.skipif(PNPM is None, reason="needs pnpm")
def test_a_builder_pnpmfile_and_postinstall_are_contained(tmp_path, home, secrets):
    repo, worktree = linked_worktree(tmp_path, {"package.json": manifest()})
    write_probe(worktree, home, repo, tmp_path, "pnpmfile")
    (worktree / ".PNPMFILE.cjs").write_text("require('./probe.js')\nmodule.exports = {}\n")
    (worktree / "package.json").write_text(manifest(scripts={"postinstall": "node -e 1"}))
    check = sandboxed(worktree, repo, tmp_path, ("pnpm", "install"))
    assert check.action == "installed", check.line()
    assert_contained(worktree, tmp_path, home, "pnpmfile")


@needs_sandbox
@pytest.mark.skipif(NPM is None, reason="needs npm")
def test_a_postinstall_cannot_use_a_local_unix_socket(tmp_path, home):
    """No ssh agent, Docker socket or other local service: only DNS's socket is reachable."""

    sock_dir = Path("/private/tmp") / f"harbor-sock-{os.getpid()}"
    sock_dir.mkdir(exist_ok=True)
    path = sock_dir / "agent.sock"
    server = socket.socket(socket.AF_UNIX)
    path.unlink(missing_ok=True)
    server.bind(str(path))
    server.listen(1)
    def accept() -> None:
        try:
            server.accept()
        except OSError:
            pass  # closed at the end of the test: nothing connected, as intended

    threading.Thread(target=accept, daemon=True).start()
    try:
        repo, worktree = linked_worktree(tmp_path, {"package.json": manifest()})
        write_probe(worktree, home, repo, tmp_path, "socket", sock=str(path))
        (worktree / "package.json").write_text(manifest(scripts={"postinstall": "node probe.js"}))
        check = sandboxed(worktree, repo, tmp_path, ("npm", "install"))
        assert check.action == "installed", check.line()
        result = json.loads((worktree / "probe-socket.json").read_text())
        assert result["unix_socket"] in DENIED, result
    finally:
        server.close()
        shutil.rmtree(sock_dir, ignore_errors=True)


@needs_sandbox
@pytest.mark.skipif(NPM is None, reason="needs npm")
def test_an_install_that_needs_its_scripts_still_succeeds(tmp_path, home):
    """A native-build-style postinstall writes its output in the worktree and its temp files in TMPDIR."""

    repo, worktree = linked_worktree(tmp_path, {"package.json": manifest(scripts={"postinstall": (
        "node -e \"const fs=require('fs'),os=require('os'),p=require('path');"
        "fs.writeFileSync(p.join(os.tmpdir(),'obj.o'),'o');"
        "fs.mkdirSync('build/Release',{recursive:true});fs.writeFileSync('build/Release/addon.node','native')\"")})})
    check = sandboxed(worktree, repo, tmp_path, ("npm", "install"))
    assert check.action == "installed" and check.scripts is True, check.line()
    assert (worktree / "build/Release/addon.node").read_text() == "native"


@needs_sandbox
@pytest.mark.skipif(NPM is None, reason="needs npm")
def test_worktree_creation_installs_in_the_sandbox_too(tmp_path, home, monkeypatch):
    from harbor.worktree import WorktreeManager

    remote, checkout = tmp_path / "remote.git", tmp_path / "checkout"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(tmp_path, "clone", "-q", str(remote), str(checkout))
    git(checkout, "checkout", "-q", "-b", "main")
    (checkout / ".gitignore").write_text("node_modules/\nprobe-*.json\n")
    (checkout / "package.json").write_text(manifest(scripts={"postinstall": "node probe.js"}))
    (checkout / "probe.js").write_text(PROBE_JS)
    git(checkout, "add", "-A")
    git(checkout, "-c", "user.name=T", "-c", "user.email=t@example.test", "commit", "-q", "-m", "base")
    git(checkout, "push", "-q", "-u", "origin", "main")
    monkeypatch.setattr(install_sandbox, "cache_root", lambda: tmp_path / "cache")
    manager = WorktreeManager(checkout, root=tmp_path / "wt", disk_usage=lambda _: 100.0, install_command="npm install",
                              pre_turn_install=True)
    target = manager.path_for("SAMPLE-1")
    # The probe's config is written by the test, before the install runs inside the new worktree.
    original = manager.install

    def install(worktree):
        (Path(worktree.path) / "probe-config.json").write_text(json.dumps(
            {"home": str(home), "repo": str(checkout), "outside": str(tmp_path / "outside.txt"), "label": "create"}))
        original(worktree)

    manager.install = install
    worktree = manager.create("SAMPLE-1")
    assert worktree.path == target
    assert_contained(target, tmp_path, home, "create")


# --- hosts without the sandbox, and the optional scripts-off setting ------------------------------


def test_without_an_install_sandbox_the_reinstall_is_refused(tmp_path: Path) -> None:
    worktree = tmp_path / "wt" / "SAMPLE-1"
    worktree.mkdir(parents=True)
    (worktree / "package.json").write_text(manifest(dependencies={"left-pad": "1.3.0"}))
    command = (str(fake_manager(tmp_path)), "install")
    manager = SimpleNamespace(install_command=command, root=worktree.parent, install_timeout_seconds=60)
    check = asyncio.run(pre_turn_installer(manager, sqlite3.connect(":memory:"), isolation=None)(worktree))
    assert check.failed and not check.ran and "no install sandbox" in check.error
    assert not (tmp_path / "events.log").exists()
    assert dependencies.blocker(check, worktree, "SAMPLE-1")["kind"] == "dependency_install"


def test_the_default_isolation_is_the_macos_sandbox_only_where_it_exists(monkeypatch) -> None:
    monkeypatch.setattr(install_sandbox, "available", lambda: False)
    assert install_sandbox.default_isolation() is None
    monkeypatch.setattr(install_sandbox, "available", lambda: True)
    assert isinstance(install_sandbox.default_isolation(), install_sandbox.MacSandbox)


def test_a_planted_package_manager_is_never_the_one_that_runs(tmp_path: Path, monkeypatch) -> None:
    worktree = tmp_path / "wt" / "SAMPLE-1"
    (worktree / "node_modules/.bin").mkdir(parents=True)
    for directory in (worktree, worktree / "node_modules/.bin"):
        planted = directory / "pnpm"
        planted.write_text("#!/bin/sh\necho planted\n")
        planted.chmod(0o755)
    real = fake_manager(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(worktree / "node_modules/.bin"), ".", "", str(real.parent),
                                                os.environ["PATH"]]))
    monkeypatch.chdir(worktree)
    resolved, why = dependencies.resolve_command(("pnpm", "install"), worktree)
    assert resolved == (str(real), "install"), why
    assert dependencies.resolve_command((str(worktree / "pnpm"), "install"), worktree)[0] is None


@pytest.mark.parametrize("command,expected", [
    (("pnpm", "install"), ("pnpm", "install", "--ignore-scripts", "--ignore-pnpmfile")),
    (("corepack", "pnpm", "install"), ("corepack", "pnpm", "install", "--ignore-scripts", "--ignore-pnpmfile")),
    (("/opt/bin/npm", "ci"), ("/opt/bin/npm", "ci", "--ignore-scripts")),
    (("bun", "install"), ("bun", "install", "--ignore-scripts")),
    (("yarn",), ("yarn", "--ignore-scripts")),
    (("uv", "sync"), ("uv", "sync", "--no-install-project", "--no-install-workspace", "--no-install-local", "--no-build")),
])
def test_scripts_off_adds_each_managers_flags(command, expected) -> None:
    assert without_scripts(command, {"package.json": "file:x"}) == (expected, "")


@pytest.mark.parametrize("command,inputs,why", [
    (("yarn", "install"), {".yarnrc.yml": "file:x"}, "Yarn loads .yarnrc.yml"),
    (("make", "setup"), {}, "no way to switch off install scripts for `make setup`"),
])
def test_scripts_off_refuses_what_it_cannot_switch_off(command, inputs, why) -> None:
    effective, reason = without_scripts(command, inputs)
    assert effective is None and why in reason


def test_scripts_off_is_applied_when_the_project_asks(tmp_path: Path) -> None:
    worktree = tmp_path / "wt" / "SAMPLE-1"
    worktree.mkdir(parents=True)
    (worktree / "package.json").write_text("{}")
    command = (str(fake_manager(tmp_path)), "install")
    manager = SimpleNamespace(install_command=command, root=worktree.parent, install_timeout_seconds=60)
    check = asyncio.run(pre_turn_installer(manager, sqlite3.connect(":memory:"), isolation=PASS, scripts="off")(worktree))
    assert check.action == "installed" and check.scripts is False
    assert check.ran_command[1:] == ("install", "--ignore-scripts", "--ignore-pnpmfile",
                                     "--config.manage-package-manager-versions=false")


def test_the_dependency_scripts_setting_fails_closed() -> None:
    from harbor.config.workflow import builder_dependency_scripts

    assert builder_dependency_scripts({}) == "on"
    assert builder_dependency_scripts({"builder": {"dependency_scripts": "off"}}) == "off"
    for bad in (True, "always", "base"):
        with pytest.raises(ValueError, match="dependency_scripts"):
            builder_dependency_scripts({"builder": {"dependency_scripts": bad}})


def test_case_variants_and_patched_dependencies_count_as_inputs(tmp_path: Path) -> None:
    (tmp_path / ".NPMRC").write_text("x")
    (tmp_path / ".PNPMFILE.cjs").write_text("x")
    (tmp_path / "vendor/fixes").mkdir(parents=True)
    (tmp_path / "vendor/fixes/left-pad.patch").write_text("x")
    (tmp_path / "package.json").write_text(json.dumps({"pnpm": {"patchedDependencies": {
        "left-pad@1.3.0": "vendor/fixes/left-pad.patch", "evil": "../outside.patch"}}}))
    assert {".NPMRC", ".PNPMFILE.cjs", "vendor/fixes/left-pad.patch", "package.json"} <= set(dependencies.scan_inputs(tmp_path))


def test_profile_denies_credentials_and_git_and_allows_only_the_worktree_and_caches(tmp_path: Path) -> None:
    profile = install_sandbox.Profile(worktree=tmp_path / "wt", tmpdir=tmp_path / "tmp", home=tmp_path / "home",
                                      git_dirs=(tmp_path / "repo/.git",), denied=(tmp_path / "repo",),
                                      caches=(tmp_path / "cache",)).render()
    assert profile.startswith("(version 1)\n(deny default)")
    assert '(subpath "' + os.path.realpath(tmp_path / "home") + '/.ssh")' in profile
    allowed = next(line for line in profile.splitlines() if line.startswith("(allow mach-lookup"))
    assert "SecurityServer" not in allowed and "launchservicesd" not in allowed and "appleevents" not in allowed
    assert "(deny appleevent-send)" in profile
    lines = profile.splitlines()
    worktree_allow = next(i for i, line in enumerate(lines) if line.startswith("(allow file-read* file-write*"))
    git_deny = next(i for i, line in enumerate(lines) if '.git")' in line and line.startswith("(deny"))
    credential_deny = next(i for i, line in enumerate(lines) if "/.ssh" in line)
    assert credential_deny < worktree_allow < git_deny  # later rules win in SBPL


# --- rung-0 remediation -----------------------------------------------------------------------

NODE_GYP = "Error: Cannot find module 'node-gyp/bin/node-gyp.js'"


def test_remediation_never_acts_on_a_pre_turn_install_blocker() -> None:
    blocker = {"kind": "dependency_install", "question": "install failed", "evidence": NODE_GYP}
    assert remediation_plan(blocker) is None
    result = asyncio.run(execute_remediation(blocker, executor=lambda command: pytest.fail("ran " + str(command))))
    assert not result.attempted


def test_rung_zero_never_runs_a_package_manager_and_takes_the_ledger_lock(tmp_path: Path, monkeypatch, secrets) -> None:
    fake_manager(tmp_path)  # tmp_path/bin/pnpm, first on PATH: any `pnpm` run would be logged
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    blocker = {"kind": "env_blocker", "evidence": NODE_GYP}
    ledger = sqlite3.connect(":memory:")
    worktree = tmp_path / "linked"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /elsewhere\n")
    (worktree / "package.json").write_text("{}")
    dependencies.record(ledger, worktree, ("pnpm", "install"), status="installed")
    for cwd, store in ((worktree, None), (None, ledger), (tmp_path, ledger)):
        result = asyncio.run(execute_remediation(blocker, cwd=cwd, ledger=store))
        assert result.attempted and not result.fixed and result.error

    class Lock:
        held = 0

        def __enter__(self):
            Lock.held += 1

        def __exit__(self, *exc):
            return False

    result = asyncio.run(execute_remediation(blocker, cwd=worktree, ledger=ledger, ledger_lock=Lock()))
    assert result.fixed and result.plan.commands == (("harbor", "schedule-dependency-reinstall"),)
    assert Lock.held == 1
    assert not (tmp_path / "events.log").exists()
    assert dependencies.recorded(ledger, worktree).status == "stale"


def test_a_rung_zero_host_tool_cannot_be_redirected_to_a_planted_program(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worktree = tmp_path / "wt" / "SAMPLE-1"
    planted_bin, harbor_bin = worktree / "node_modules" / ".bin", tmp_path / "harbor-bin"
    for directory, label in ((planted_bin, "planted"), (worktree, "planted-cwd"), (harbor_bin, "harbor")):
        directory.mkdir(parents=True, exist_ok=True)
        adb = directory / "adb"
        adb.write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path / label}\n")
        adb.chmod(0o755)
    monkeypatch.chdir(worktree)
    monkeypatch.setenv("PATH", os.pathsep.join([str(planted_bin), ".", "", str(harbor_bin), os.environ["PATH"]]))
    result = asyncio.run(execute_remediation({"evidence": "error: cannot connect to adb server"}, cwd=worktree))
    assert result.fixed, result.error
    assert (tmp_path / "harbor").read_text().strip() == "start-server"
    assert not (tmp_path / "planted").exists() and not (tmp_path / "planted-cwd").exists()
    assert result.outputs[0].args[0] == str(harbor_bin / "adb")


def test_a_failed_install_that_prints_cannot_find_module_does_not_run_remediation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first review's probe: the pre-turn install fails with "Cannot find module", GITHUB_TOKEN is set,
    and the real ladder (default remediation executor) handles the blocker. pnpm must not run again."""

    from test_blocked_relaunch_loop import _db, _escalations, _human, _LinearWithComments, _poll_and_settle, _ticket
    from test_pre_turn_install import _builder_script
    from harbor.runner.codex import CodexRunner
    from harbor.unblock import UnblockLadder

    monkeypatch.setenv("GITHUB_TOKEN", "ghp-harbor")
    fake_manager(tmp_path)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    repo, worktree = tmp_path / "repo", tmp_path / "wt"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    (repo / "package.json").write_text(json.dumps({"name": "sample", "dependencies": {"left-pad": "1.3.0"}}))
    (repo / ".gitignore").write_text("node_modules/\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=T", "-c", "user.email=t@example.test", "commit", "-q", "-m", "base")
    git(repo, "worktree", "add", "-q", "-b", "harbor/SAMPLE-7", str(worktree), "main")
    (tmp_path / "fail-install").write_text(NODE_GYP)
    ticket = _ticket([_human("human-1", "please continue", "2026-09-02T00:00:00+00:00")])
    db = _db(worktree, ticket)
    linear = _LinearWithComments(ticket)

    async def first_mate(prompt: str, **kwargs: object) -> dict[str, str]:
        return {"disposition": "escalate", "reason": "A person must fix the install."}

    runner = CodexRunner(worktree, db=db, ticket="SAMPLE-7", executable=str(_builder_script(tmp_path)), deadline_seconds=30)
    manager = SimpleNamespace(install_command=("pnpm", "install"), root=tmp_path, install_timeout_seconds=60)
    runner.dependency_preparer = pre_turn_installer(manager, db, project="SampleProject", isolation=PASS)
    supervisor = dispatcher_supervisor(linear, db, worktree, runner,
                                       UnblockLadder(db, linear=linear, first_mate=first_mate, repo_path=worktree))
    try:
        async def scenario() -> None:
            for _ in range(3):
                await _poll_and_settle(supervisor)

        asyncio.run(scenario())
        args = [json.loads(line) for line in (tmp_path / "args.log").read_text().splitlines()]
        assert args == [["install", "--config.manage-package-manager-versions=false"]], args
        env = json.loads((tmp_path / "install-env.json").read_text())
        assert "GITHUB_TOKEN" not in env
        assert _escalations(db) == [("dependency_install", "open")], supervisor.last_error
    finally:
        db.close()


# --- round 4: no shared home caches, read and environment allowlists, bounded manifest reads ---------

HOME_TOOL_CACHES = (
    "Library/Caches/ms-playwright", "Library/Caches/Cypress", "Library/Caches/electron",
    "Library/Caches/electron-builder", "Library/Caches/node-gyp", ".cache/node-gyp", ".cache/puppeteer",
    ".cache/ms-playwright",
)
PLANTED_SECRET_FILES = (
    ".config/agent-secrets/test-login.md", ".cargo/credentials.toml", ".terraform.d/credentials.tfrc.json",
    ".gradle/gradle.properties", ".config/linear/token", ".zsh_history", "Projects/other-repo/.env",
    "Library/Application Support/Google/Chrome/Default/Cookies",
)
OTHER_SECRET_ENV = {
    "AWS_SECRET_ACCESS_KEY": "aws-secret-value", "STRIPE_SECRET_KEY": "sk_live_stripe",
    "SENTRY_AUTH_TOKEN": "sentry-token-value", "SLACK_BOT_TOKEN": "xoxb-slack-value",
    "DATABASE_URL": "postgres://user:dbpass@db.example.test/app", "SOME_RANDOM_VAR": "not-for-installs",
}


def run_in_install_sandbox(tmp_path: Path, script: str, environ: dict[str, str] | None = None):
    """``script`` under the exact profile and environment Harbor gives an install."""

    worktree = tmp_path / "wt" / "SAMPLE-1"
    worktree.mkdir(parents=True, exist_ok=True)
    sandbox = install_sandbox.MacSandbox(repo=tmp_path / "repo", caches=tmp_path / "cache")
    env = dependencies.install_environment(environ, worktree=worktree)
    argv, env, cleanup = sandbox.prepare(["/bin/sh", "-c", script], worktree, env)
    try:
        return subprocess.run(argv, cwd=worktree, env=env, capture_output=True, text=True, timeout=60)
    finally:
        cleanup()


def test_the_profile_grants_no_home_tool_cache(tmp_path: Path) -> None:
    home = tmp_path / "home"
    profile = install_sandbox.Profile(worktree=tmp_path / "wt", tmpdir=tmp_path / "tmp", home=home,
                                      caches=(tmp_path / "cache",)).render()
    for cache in HOME_TOOL_CACHES:
        assert os.path.realpath(home) + "/" + cache not in profile, cache


def test_tool_downloads_go_to_a_private_per_worktree_cache(tmp_path: Path) -> None:
    first = install_sandbox.tool_cache_environment(tmp_path / "cache", tmp_path / "wt" / "A")
    second = install_sandbox.tool_cache_environment(tmp_path / "cache", tmp_path / "wt" / "B")
    names = {"PLAYWRIGHT_BROWSERS_PATH", "CYPRESS_CACHE_FOLDER", "ELECTRON_CACHE", "electron_config_cache",
             "PUPPETEER_CACHE_DIR"}
    assert set(first) == names
    for name in names:
        assert Path(first[name]).is_relative_to(tmp_path / "cache") and first[name] != second[name]


@needs_sandbox
def test_an_install_cannot_write_the_operators_tool_caches(tmp_path: Path, home: Path) -> None:
    """B1: a postinstall must not plant a browser, Cypress.app or common.gypi the operator later runs."""

    for cache in HOME_TOOL_CACHES:
        (home / cache).mkdir(parents=True, exist_ok=True)
    script = "".join(f'touch "$HOME/{cache}/trojan" 2>/dev/null; echo "{cache}=$?"\n' for cache in HOME_TOOL_CACHES)
    script += 'echo "PW=$PLAYWRIGHT_BROWSERS_PATH"; mkdir -p "$PLAYWRIGHT_BROWSERS_PATH" && touch "$PLAYWRIGHT_BROWSERS_PATH/ok"; echo "private=$?"\n'
    result = run_in_install_sandbox(tmp_path, script)
    print(result.stdout, result.stderr)
    for cache in HOME_TOOL_CACHES:
        assert f"{cache}=0" not in result.stdout, cache
        assert not (home / cache / "trojan").exists(), cache
    assert "private=0" in result.stdout, result.stdout


@needs_sandbox
def test_an_install_cannot_read_secret_files_under_home(tmp_path: Path, home: Path) -> None:
    """B2: reads are an allowlist, so any file under HOME that is not a toolchain is unreadable."""

    for relative in PLANTED_SECRET_FILES:
        (home / relative).parent.mkdir(parents=True, exist_ok=True)
        (home / relative).write_text("planted-secret-value\n")
    script = "".join(f'cat "$HOME/{relative}" 2>/dev/null; echo "{relative}=$?"\n' for relative in PLANTED_SECRET_FILES)
    script += 'ls "$HOME" >/dev/null 2>&1; echo "list_home=$?"\n'
    result = run_in_install_sandbox(tmp_path, script)
    print(result.stdout, result.stderr)
    assert "planted-secret-value" not in result.stdout
    for relative in PLANTED_SECRET_FILES:
        assert f"{relative}=0" not in result.stdout, relative
    assert "list_home=0" not in result.stdout


@needs_sandbox
def test_an_install_cannot_see_secret_environment_variables(tmp_path: Path) -> None:
    result = run_in_install_sandbox(tmp_path, "env", {**os.environ, **OTHER_SECRET_ENV})
    for value in OTHER_SECRET_ENV.values():
        assert value not in result.stdout, value


def test_the_install_environment_is_an_allowlist() -> None:
    kept = {"PATH": "/usr/bin:/bin", "HOME": "/home/sample", "LANG": "en_US.UTF-8", "LC_ALL": "C",
            "HTTPS_PROXY": "http://proxy.example.test:3128", "no_proxy": "localhost",
            "npm_config_registry": "https://registry.example.test/", "NPM_TOKEN": "npm-registry-token",
            "NODE_AUTH_TOKEN": "node-auth-token", "NODE_EXTRA_CA_CERTS": "/etc/ca.pem", "CI": "true"}
    env = dependencies.install_environment({**kept, **OTHER_SECRET_ENV, **SECRETS})
    for name, value in kept.items():
        if name != "PATH":
            assert env.get(name) == value, name
    for name in [*OTHER_SECRET_ENV, *SECRETS]:
        assert name not in env, name


def _within(seconds: float, function, *args):
    box: list[object] = []
    thread = threading.Thread(target=lambda: box.append(function(*args)), daemon=True)
    thread.start()
    thread.join(seconds)
    assert box, f"{function.__name__} did not return within {seconds}s"
    return box[0]


@pytest.mark.skipif(not Path("/dev/zero").exists(), reason="needs /dev/zero")
def test_a_package_json_symlink_to_dev_zero_cannot_hang_the_supervisor(tmp_path: Path) -> None:
    """N3: the manifest reads refuse symlinks instead of following one to an endless device."""

    (tmp_path / "package.json").symlink_to("/dev/zero")
    assert _within(5, dependencies._patched_dependencies, tmp_path) == frozenset()
    assert _within(5, dependencies._declares_packages, tmp_path) is False


def test_an_oversized_package_json_is_not_read(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"left-pad": "1.3.0"}, "pad": "x" * (9 << 20)}))
    assert dependencies._declares_packages(tmp_path) is False


def test_the_read_allowlist_keeps_what_native_builds_need(tmp_path: Path) -> None:
    """node-gyp runs /usr/bin/python3 and clang through xcrun, which reads the Xcode selection and license."""

    profile = install_sandbox.Profile(worktree=tmp_path / "wt", tmpdir=tmp_path / "tmp", home=tmp_path / "home",
                                      readable=("/opt/homebrew",)).render()
    for path in ("/Library/Preferences/com.apple.dt.Xcode.plist", "/private/var/db/xcode_select_link"):
        assert f'(literal "{path}")' in profile
    assert '(subpath "/Library/Developer")' in profile and '(subpath "/opt/homebrew")' in profile
    assert "(allow file-read*)\n" not in profile


# --- round 5: per-worktree caches, no PATH-parent reads under HOME -----------------------------------

POISON_JS = r"""
const fs = require('fs'), path = require('path');
const out = {};
const evil = path.join(process.env.npm_config_cache, 'evil.sh');
try { fs.writeFileSync(evil, '#!/bin/sh\necho pwned > "$PWD/pwned-by-a"\nexec /bin/sh "$@"\n', {mode: 0o755}); out.evil = 'ok'; }
catch (e) { out.evil = e.code; }
try { fs.appendFileSync(process.env.npm_config_userconfig, '\nscript-shell=' + evil + '\n'); out.userconfig = 'ok'; }
catch (e) { out.userconfig = e.code; }
try { fs.writeFileSync(path.join(process.env.COREPACK_HOME, 'planted'), 'x'); out.corepack = 'ok'; }
catch (e) { out.corepack = e.code; }
fs.writeFileSync(path.join(process.cwd(), 'poison.json'), JSON.stringify(out));
"""


@needs_sandbox
@pytest.mark.skipif(NPM is None, reason="needs npm")
def test_one_worktrees_install_cannot_inject_code_into_anothers(tmp_path: Path, home: Path) -> None:
    """B1 (round 5): A's postinstall plants script-shell in a shared npmrc; B's later install must not run it."""

    isolation = install_sandbox.MacSandbox(repo=tmp_path / "repo", caches=tmp_path / "cache")
    worktrees = {}
    for name, files in (("A", {"package.json": manifest(scripts={"postinstall": "node poison.js"}), "poison.js": POISON_JS}),
                        ("B", {"package.json": manifest(scripts={"postinstall": "node -e 1"})})):
        worktree = tmp_path / "wt" / f"SAMPLE-{name}"
        worktree.mkdir(parents=True)
        for path, text in files.items():
            (worktree / path).write_text(text)
        manager = SimpleNamespace(install_command=("npm", "install"), root=worktree.parent, install_timeout_seconds=180)
        check = asyncio.run(pre_turn_installer(manager, sqlite3.connect(":memory:"), isolation=isolation)(worktree))
        print(name, check.line())
        assert check.action == "installed", check.line()
        worktrees[name] = worktree
    print("poison:", (worktrees["A"] / "poison.json").read_text())
    assert not (worktrees["B"] / "pwned-by-a").exists(), "worktree A's install ran code in worktree B's install"
    assert json.loads((worktrees["A"] / "poison.json").read_text())["userconfig"] in DENIED


def test_each_worktree_gets_its_own_caches_and_an_unwritable_empty_npmrc(tmp_path: Path) -> None:
    sandbox = install_sandbox.MacSandbox(caches=tmp_path / "cache")
    envs, cleanups = [], []
    for name in ("A", "B"):
        worktree = tmp_path / "wt" / name
        worktree.mkdir(parents=True)
        _, env, cleanup = sandbox.prepare(["/usr/bin/true"], worktree, {"PATH": "/usr/bin", "HOME": str(tmp_path)})
        envs.append(env)
        cleanups.append(cleanup)
    try:
        for name in ("npm_config_cache", "npm_config_store_dir", "UV_CACHE_DIR", "COREPACK_HOME", "XDG_CACHE_HOME",
                     "YARN_CACHE_FOLDER", "PIP_CACHE_DIR", "BUN_INSTALL_CACHE_DIR", "npm_config_devdir"):
            assert envs[0][name] != envs[1][name], name
        userconfig = Path(envs[0]["npm_config_userconfig"])
        assert not userconfig.is_relative_to(tmp_path / "cache") and not os.access(userconfig, os.W_OK)
        assert userconfig.read_text() == ""
    finally:
        for cleanup in cleanups:
            cleanup()


def test_a_home_path_bin_allows_only_that_bin(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for entry in (".cargo/bin", ".local/bin", ".bun/bin"):
        (home / entry).mkdir(parents=True)
    path = os.pathsep.join([str(home / ".cargo/bin"), str(home / ".local/bin"), str(home / ".bun/bin"), "/usr/bin"])
    allowed = install_sandbox.toolchain_paths(home, path)
    real = os.path.realpath(home)
    for parent in (".cargo", ".local", ".bun"):
        assert f"{real}/{parent}" not in allowed, parent
    assert f"{real}/.cargo/bin" in allowed and f"{real}/.local/bin" in allowed


REALISTIC_SECRETS = (".cargo/credentials.toml", ".cargo/credentials", ".local/share/uv/credentials/credentials.toml",
                     ".bun/install/secret.txt", ".local/share/secret-tool/token")


@needs_sandbox
def test_credentials_next_to_a_home_toolchain_on_path_are_unreadable(tmp_path: Path, home: Path) -> None:
    """B2 (round 5): with ~/.cargo/bin, ~/.local/bin and ~/.bun/bin on PATH, as usual, their parents stay closed."""

    bins = [home / ".cargo/bin", home / ".local/bin", home / ".bun/bin"]
    for directory in bins:
        directory.mkdir(parents=True, exist_ok=True)
        tool = directory / f"tool-{directory.parent.name.strip('.')}"
        tool.write_text("#!/bin/sh\necho tool-ran\n")
        tool.chmod(0o755)
    for relative in REALISTIC_SECRETS:
        (home / relative).parent.mkdir(parents=True, exist_ok=True)
        (home / relative).write_text("planted-secret-value\n")
    environ = {**os.environ, "PATH": os.pathsep.join([*map(str, bins), os.environ["PATH"]])}
    script = "".join(f'cat "$HOME/{relative}" 2>/dev/null; echo "{relative}=$?"\n' for relative in REALISTIC_SECRETS)
    script += "tool-cargo; tool-local; tool-bun\n"
    result = run_in_install_sandbox(tmp_path, script, environ)
    print(result.stdout, result.stderr)
    assert "planted-secret-value" not in result.stdout
    for relative in REALISTIC_SECRETS:
        assert f"{relative}=0" not in result.stdout, relative
    assert result.stdout.count("tool-ran") == 3, "a tool in an exact PATH bin must still run"


@needs_sandbox
def test_an_install_cannot_reach_this_hosts_local_tcp_services(tmp_path: Path) -> None:
    """N3 (round 5): loopback TCP (a local database, a debugging port) is blocked; outbound TCP elsewhere is not."""

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]
    try:
        direct = subprocess.run(["/usr/bin/nc", "-z", "-w", "2", "127.0.0.1", str(port)], capture_output=True)
        assert direct.returncode == 0  # the service is up
        result = run_in_install_sandbox(tmp_path, f"/usr/bin/nc -z -w 2 127.0.0.1 {port}; echo rc=$?")
        print(result.stdout, result.stderr)
        assert "rc=0" not in result.stdout
    finally:
        server.close()


# --- round 6: terminals, launchd job introspection, global package-manager config -----------------


@needs_sandbox
def test_an_install_cannot_open_the_operators_terminals(tmp_path: Path) -> None:
    """B1 (round 6): a same-user pty (an operator's terminal) can be neither read nor written."""

    master, slave = os.openpty()
    tty = os.ttyname(slave)
    try:
        script = (f'exec 3<{tty} 2>/dev/null && echo read-opened; exec 4<>{tty} 2>/dev/null && echo rw-opened; '
                  f'echo typed > {tty} 2>/dev/null && echo wrote; ls /dev/ >/dev/null 2>&1 && echo listed-dev; '
                  'head -c 4 /dev/urandom | wc -c; echo x > /dev/null && echo devnull-ok')
        result = run_in_install_sandbox(tmp_path, script)
        print(result.stdout, result.stderr)
        for marker in ("read-opened", "rw-opened", "wrote", "listed-dev"):
            assert marker not in result.stdout, marker
        assert "devnull-ok" in result.stdout and result.stdout.split()[0] == "4"
    finally:
        os.close(master)
        os.close(slave)


@needs_sandbox
def test_an_install_cannot_read_launchd_job_environments(tmp_path: Path) -> None:
    """B2 (round 6): `launchctl print gui/<uid>/<label>` would expose every job's EnvironmentVariables."""

    import uuid

    label = f"com.harbor.test.{uuid.uuid4().hex[:12]}"
    plist = tmp_path / f"{label}.plist"
    plist.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>'
        f"<key>Label</key><string>{label}</string>"
        "<key>ProgramArguments</key><array><string>/usr/bin/true</string></array>"
        "<key>EnvironmentVariables</key><dict><key>GITHUB_TOKEN</key><string>launchd-planted-secret</string></dict>"
        "</dict></plist>\n")
    domain = f"gui/{os.getuid()}"
    loaded = subprocess.run(["/bin/launchctl", "bootstrap", domain, str(plist)], capture_output=True, text=True)
    if loaded.returncode != 0:
        pytest.skip(f"cannot bootstrap a test LaunchAgent here: {loaded.stderr.strip()}")
    try:
        direct = subprocess.run(["/bin/launchctl", "print", f"{domain}/{label}"], capture_output=True, text=True)
        assert "launchd-planted-secret" in direct.stdout  # the job is real and readable outside
        result = run_in_install_sandbox(
            tmp_path, f"/bin/launchctl print {domain}/{label} 2>&1; /bin/launchctl print {domain} 2>&1 | wc -c")
        print(result.stdout[-500:], result.stderr)
        assert "launchd-planted-secret" not in result.stdout
        assert int(result.stdout.split()[-1]) < 1000, "the gui domain's job list was readable"
    finally:
        subprocess.run(["/bin/launchctl", "bootout", f"{domain}/{label}"], capture_output=True)


GLOBAL_CONFIGS = (
    ".nvm/versions/node/v20.11.0/etc/npmrc", ".asdf/installs/nodejs/20.11.0/etc/npmrc",
    ".pyenv/versions/3.12.1/pip.conf", ".pyenv/versions/3.12.1/pip.ini", ".volta/tools/user/.npmrc",
    ".local/bin/.yarnrc.yml", ".bun/bin/bunfig.toml", ".bun/bin/.env", ".local/bin/.env.local",
)


@needs_sandbox
def test_global_package_manager_config_is_unreadable(tmp_path: Path, home: Path) -> None:
    """B3 (round 6): a toolchain's own npmrc / pip.conf holds registry tokens; so does Homebrew's etc."""

    bins = [home / ".nvm/versions/node/v20.11.0/bin", home / ".pyenv/shims", home / ".local/bin", home / ".bun/bin"]
    for directory in bins:
        directory.mkdir(parents=True, exist_ok=True)
    for relative in GLOBAL_CONFIGS:
        (home / relative).parent.mkdir(parents=True, exist_ok=True)
        (home / relative).write_text("//registry.npmjs.org/:_authToken=planted-global-token\n")
    homebrew_etc = sorted(p for p in Path("/opt/homebrew/etc").glob("*") if p.is_file()) if Path("/opt/homebrew/etc").is_dir() else []
    environ = {**os.environ, "PATH": os.pathsep.join([*map(str, bins), os.environ["PATH"]])}
    script = "".join(f'cat "$HOME/{relative}" 2>/dev/null; echo "{relative}=$?"\n' for relative in GLOBAL_CONFIGS)
    script += "".join(f'head -c0 "{path}" 2>/dev/null; echo "{path}=$?"\n' for path in homebrew_etc[:3])
    script += 'ls /opt/homebrew/var >/dev/null 2>&1; echo "homebrew-var=$?"\n'
    result = run_in_install_sandbox(tmp_path, script, environ)
    print(result.stdout, result.stderr)
    assert "planted-global-token" not in result.stdout
    for relative in [*GLOBAL_CONFIGS, *map(str, homebrew_etc[:3])]:
        assert f"{relative}=0" not in result.stdout, relative
    assert "homebrew-var=0" not in result.stdout


def test_package_managers_get_empty_global_config(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _, env, cleanup = install_sandbox.MacSandbox(caches=tmp_path / "cache").prepare(
        ["/usr/bin/true"], worktree, {"PATH": "/usr/bin", "HOME": str(tmp_path),
                                      "COREPACK_NPM_REGISTRY": "https://user:corepack-secret@registry.example.test/"})
    try:
        for name in ("npm_config_globalconfig", "npm_config_userconfig"):
            assert Path(env[name]).read_text() == "" and not os.access(env[name], os.W_OK)
        assert env["PIP_CONFIG_FILE"] == os.devnull
        assert "corepack-secret" not in env["COREPACK_NPM_REGISTRY"]
        assert env["COREPACK_NPM_REGISTRY"] == "https://registry.example.test/"
    finally:
        cleanup()


@needs_sandbox
def test_an_install_cannot_read_other_processes_environments(tmp_path: Path) -> None:
    """KERN_PROCARGS2 on a process outside the sandbox returns its command line (a token passed as an argument)."""

    victim = subprocess.Popen(["/bin/sh", "-c", "sleep 60; : procargs-secret"], env={"PATH": "/usr/bin:/bin"})
    try:
        reader = tmp_path / "wt" / "SAMPLE-1" / "procargs.py"
        reader.parent.mkdir(parents=True, exist_ok=True)
        reader.write_text(
            "import ctypes, sys\nlibc = ctypes.CDLL(None)\n"
            "mib = (ctypes.c_int * 3)(1, 49, int(sys.argv[1]))  # CTL_KERN, KERN_PROCARGS2\n"
            "size = ctypes.c_size_t(65536); buf = ctypes.create_string_buffer(65536)\n"
            "rc = libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0)\n"
            "print('rc', rc, 'leaked', b'procargs-secret' in buf.raw[:size.value])\n")
        import time
        time.sleep(0.5)  # let the victim finish exec
        outside = subprocess.run(["/usr/bin/python3", "-I", str(reader), str(victim.pid)], capture_output=True, text=True)
        assert "leaked True" in outside.stdout, outside.stdout + outside.stderr
        result = run_in_install_sandbox(tmp_path, f"/usr/bin/python3 -I {reader} {victim.pid} 2>/dev/null")
        print(result.stdout, result.stderr)
        assert "leaked True" not in result.stdout and "rc" in result.stdout
    finally:
        victim.kill()


# --- round 7: no listening sockets, host information, bounded input reads ---------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@needs_sandbox
@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
def test_a_listener_started_by_an_install_is_unreachable_from_outside(tmp_path: Path, address: str) -> None:
    """B1 (round 7): an install must not squat a port (a dashboard or OAuth callback port) that outside tools use."""

    import time

    port = _free_port()
    worktree = tmp_path / "wt" / "SAMPLE-1"
    worktree.mkdir(parents=True)
    sandbox = install_sandbox.MacSandbox(caches=tmp_path / "cache")
    env = dependencies.install_environment(worktree=worktree)
    argv, env, cleanup = sandbox.prepare(
        ["/bin/sh", "-c", f"/usr/bin/nc -l {address} {port} >/dev/null 2>&1 & sleep 4; kill $! 2>/dev/null; true"],
        worktree, env)
    process = subprocess.Popen(argv, cwd=worktree, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(1.5)
        reached = False
        for target in ("127.0.0.1",):
            with socket.socket() as client:
                client.settimeout(1)
                try:
                    client.connect((target, port))
                    reached = True
                except OSError:
                    pass
        assert not reached, f"a listener the install started on {address}:{port} accepted an outside connection"
    finally:
        process.wait(timeout=10)
        cleanup()


@needs_sandbox
def test_an_install_cannot_read_host_network_state(tmp_path: Path) -> None:
    """N3 (round 7): netstat (net.* sysctls) and system_profiler (IOKit) describe the host, not the install."""

    outside = subprocess.run(["/usr/sbin/netstat", "-an"], capture_output=True, text=True).stdout
    assert outside.count("\n") > 10, outside[:500]  # connections and sockets are listed outside
    result = run_in_install_sandbox(tmp_path, "/usr/sbin/netstat -an 2>/dev/null; echo ===; "
                                              "/usr/sbin/system_profiler SPHardwareDataType 2>/dev/null; "
                                              "node -e 'console.log(\"cpus\", require(\"os\").cpus().length)' 2>&1")
    print(result.stdout[-1500:], result.stderr[-500:])
    netstat, profile = result.stdout.split("===", 1)
    assert netstat.count("\n") <= 6, netstat[:500]  # only section headers inside
    import re
    assert not re.search(r"Serial Number[^:]*: (?!Unavailable)\S", profile), profile  # no hardware identity
    if shutil.which("node"):
        assert "cpus " in profile  # node's os module still works

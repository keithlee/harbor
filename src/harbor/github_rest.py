"""GitHub REST helper the builder uses for GitHub reads and writes.

Harbor's default builder transport for GitHub. It exists because the GitHub CLI
cannot complete a TLS handshake inside Claude Code's macOS sandbox (it hangs or
fails with ``x509: OSStatus -26276``), while ``curl`` to the same API works. The
helper therefore speaks the REST API through ``curl``.

The token is read from the environment and handed to ``curl`` on stdin as a
config file, so it never appears in a process listing, on disk, or in output.
Requests only go to the configured API host: ``api`` takes a path, never a URL.

Configuration comes from the builder environment Harbor sets:

- ``HARBOR_GITHUB_API_URL``: REST base, e.g. ``https://api.github.com``
- ``HARBOR_GITHUB_REPOSITORY``: ``owner/name`` (``--repo`` overrides it)
- ``HARBOR_GITHUB_TOKEN_ENV``: name of the variable holding the token
"""
from __future__ import annotations

if __name__ == "__main__" and not __package__:
    # Run as ``python -I <this file>`` (see helper_command): -I ignores the cwd
    # and PYTHON* variables, and sys.path[0] is this file's directory. Point it
    # at Harbor's own source instead, before any other import, so a ``harbor``
    # package in the worktree or on PYTHONPATH can never stand in for it.
    import sys as _sys
    from os import path as _path

    _sys.path[0] = _path.dirname(_path.dirname(_path.abspath(__file__)))
    from harbor.github_rest import main as _main

    raise SystemExit(_main())

import argparse
import json
import os
import subprocess
import sys
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from harbor.url_credentials import reject_userinfo

DEFAULT_REST_URL = "https://api.github.com"
TOKEN_FALLBACKS = ("GITHUB_TOKEN", "GH_TOKEN")
# Where a GitHub credential belongs instead of the API URL's userinfo.
TOKEN_HINT = "GITHUB_TOKEN, GH_TOKEN or the variable named by github_token_env"
API_VERSION = "2022-11-28"


class GitHubRestError(RuntimeError):
    """A request failed; the message never contains the token."""


def rest_base_url(graphql_url: str | None) -> str:
    """Derive the REST base from Harbor's GraphQL endpoint setting.

    ``https://api.github.com/graphql`` -> ``https://api.github.com``;
    GitHub Enterprise Server ``https://host/api/graphql`` -> ``https://host/api/v3``.
    """

    url = (graphql_url or "").strip().rstrip("/")
    if not url:
        return DEFAULT_REST_URL
    if not url.startswith("https://"):
        raise ValueError("the GitHub API URL must use https")
    reject_userinfo(url, "GitHub API", TOKEN_HINT)
    if url.endswith("/api/graphql"):
        return url[: -len("/graphql")] + "/v3"
    if url.endswith("/graphql"):
        return url[: -len("/graphql")]
    return url


def require_https_api_url(graphql_url: str | None) -> str:
    """Return the GraphQL endpoint if Harbor may send a GitHub token to it.

    The same rule ``rest_base_url`` applies to the builder: https only, plus a
    host, and no userinfo (``user:secret@``), which httpx would repeat in its
    error messages; the token comes from the environment instead. Callers
    check this before building a GitHub client, so a plain-http, scheme-less
    or credential-bearing endpoint fails closed without sending a request.
    """

    url = (graphql_url or "").strip()
    if not url.startswith("https://"):
        raise ValueError("the GitHub API URL must use https")
    reject_userinfo(url, "GitHub API", TOKEN_HINT)
    try:
        host = urlsplit(url).hostname
    except ValueError:
        # urlsplit's message repeats the netloc, which may hold a credential;
        # raise outside the handler so the original is not chained either.
        host = None
    if not host:
        raise ValueError("the GitHub API URL must name a host")
    return url


def helper_command() -> list[str]:
    """argv that runs this helper from Harbor's own source, whatever the cwd or env.

    ``python -m harbor.github_rest`` puts the cwd (a builder's worktree) first
    on sys.path and imports whichever ``harbor`` that interpreter has
    installed; ``-I`` plus the bootstrap at the top of this file pin it to the
    source Harbor is running from.
    """

    from pathlib import Path

    return [sys.executable, "-I", str(Path(__file__).resolve())]


def helper_invocation() -> str:
    """``helper_command`` as one shell string."""

    import shlex

    return shlex.join(helper_command())


# What the helper's invocation pins: the API, the repository and the NAME of the
# token variable, never a secret. HARBOR_GIT_DIR and HARBOR_GIT_FETCH_URL stay in
# the builder's environment only, so an operator's clone path never has to fit
# in a permission rule.
BUILDER_HELPER_ENV = ("HARBOR_GITHUB_API_URL", "HARBOR_GITHUB_REPOSITORY", "HARBOR_GITHUB_TOKEN_ENV")


def builder_helper_invocation(env: Mapping[str, str]) -> str:
    """The exact command a builder runs for this helper, with its configuration pinned in front.

    Like Harbor's CLI runtime invocation it starts with ``/usr/bin/env K=V``,
    so a Claude builder in ``dontAsk`` mode can run it only through the exact
    ``Bash(<this>:*)`` rule Harbor approves (harbor.runner.claude), and shell
    initialization cannot point it at another API, repository or token. The
    token itself is referenced by variable name only
    (``HARBOR_GITHUB_TOKEN_ENV``); its value stays in the builder's
    environment and never appears in this string, argv or the prompt.
    """

    import shlex

    pinned = [f"{name}={env[name]}" for name in BUILDER_HELPER_ENV if str(env.get(name) or "").strip()]
    return shlex.join(["/usr/bin/env", *pinned, *helper_command()])


def token_env_name(env: Mapping[str, str], preferred: str | None = None) -> str | None:
    """Name of the first token variable that is set, without reading its value out."""

    for name in dict.fromkeys(n for n in (preferred, *TOKEN_FALLBACKS) if n):
        if env.get(name, "").strip():
            return name
    return None


def _config_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"')
        .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    )
    return f'"{escaped}"'


def curl_config(method: str, url: str, token: str, body: str | None) -> str:
    lines = [
        # No URL globbing: "{a,b}" or "[1-2]" in a path must not fan one write out into several.
        "globoff",
        f"url = {_config_quote(url)}",
        f"request = {_config_quote(method)}",
        f"header = {_config_quote('Authorization: Bearer ' + token)}",
        f"header = {_config_quote('Accept: application/vnd.github+json')}",
        f"header = {_config_quote('X-GitHub-Api-Version: ' + API_VERSION)}",
        f"header = {_config_quote('User-Agent: harbor-github-rest')}",
    ]
    if body is not None:
        if body.startswith("@"):
            raise GitHubRestError("request bodies must be JSON, not @file references")
        lines.append(f"header = {_config_quote('Content-Type: application/json')}")
        lines.append(f"data-binary = {_config_quote(body)}")
    return "\n".join(lines) + "\n"


class Client:
    def __init__(self, env: Mapping[str, str] | None = None, *, curl: str = "curl", timeout: int = 60) -> None:
        self.env = dict(os.environ if env is None else env)
        self.base = rest_base_url(self.env.get("HARBOR_GITHUB_API_URL") or DEFAULT_REST_URL)
        # Harbor names the project's token variable; then only that one is
        # used. Run by hand without it, GITHUB_TOKEN, then GH_TOKEN.
        from harbor.github_token import validate_token_env
        try:
            named = validate_token_env(self.env.get("HARBOR_GITHUB_TOKEN_ENV"), where="HARBOR_GITHUB_TOKEN_ENV")
        except ValueError as exc:  # the message never echoes the value
            raise GitHubRestError(str(exc)) from None
        if named:
            name = named if self.env.get(named, "").strip() else None
        else:
            name = token_env_name(self.env)
        if name is None:
            raise GitHubRestError(
                f"no GitHub token in the environment ({named or 'GITHUB_TOKEN or GH_TOKEN'}); "
                "the project's github_token_env names the variable to export"
            )
        self._token = self.env[name].strip()
        self.curl = curl
        self.timeout = timeout

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        if not path.startswith("/") or "://" in path or path.startswith("//"):
            raise GitHubRestError("API paths must be relative to the configured GitHub host, e.g. /repos/o/r")
        body = None if payload is None else (payload if isinstance(payload, str) else json.dumps(payload))
        config = curl_config(method.upper(), self.base + path, self._token, body)
        try:
            result = subprocess.run(
                # -q first: ignore ~/.curlrc, which could add redirects, includes or output
                # that would forward the token or corrupt the status parsing.
                [self.curl, "-q", "--silent", "--show-error", "--max-time", str(self.timeout),
                 "--config", "-", "--write-out", "\n%{http_code}"],
                input=config, capture_output=True, text=True, timeout=self.timeout + 15, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitHubRestError(f"curl could not run: {type(exc).__name__}") from None
        if result.returncode != 0:
            raise GitHubRestError(f"curl failed (exit {result.returncode}): {result.stderr.strip()[:300]}")
        text, _, status = result.stdout.rpartition("\n")
        code = int(status) if status.strip().isdigit() else 0
        data: Any = json.loads(text) if text.strip() else None
        if not 200 <= code < 300:
            message = data.get("message") if isinstance(data, dict) else text.strip()[:300]
            raise GitHubRestError(f"GitHub API {method.upper()} {path} returned {code}: {message}")
        return data


def _repo(args: argparse.Namespace, env: Mapping[str, str]) -> str:
    """The repository Harbor configured for this run. A different ``--repo`` is refused, never followed."""

    repo = (env.get("HARBOR_GITHUB_REPOSITORY") or "").strip()
    if repo.count("/") != 1 or not all(repo.split("/")):
        raise GitHubRestError("no repository configured: Harbor sets HARBOR_GITHUB_REPOSITORY from the project's "
                              "github_repository; this helper does not act on an unconfigured repository")
    requested = (args.repo or "").strip()
    if requested and requested.casefold() != repo.casefold():
        raise GitHubRestError(f"--repo {requested} is not the configured repository {repo}")
    return repo


def _read(path: str | None) -> str | None:
    if path is None:
        return None
    if path == "-":
        return sys.stdin.read()
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _pr_summary(pr: Mapping[str, Any]) -> dict[str, Any]:
    head, base = pr.get("head") or {}, pr.get("base") or {}
    return {
        "number": pr.get("number"), "url": pr.get("html_url"), "state": pr.get("state"),
        "merged": pr.get("merged"), "draft": pr.get("draft"), "title": pr.get("title"),
        "head_ref": head.get("ref"), "head_sha": head.get("sha"), "base_ref": base.get("ref"),
        "mergeable": pr.get("mergeable"), "mergeable_state": pr.get("mergeable_state"),
        "body": pr.get("body"),
    }


REBASE_REFUSED = (
    "human merge required: rebase merges can't be checked for .harbor/ changes (this repository tracks "
    ".harbor/); merge with --method squash or merge instead"
)


def _refuse_builder_sandbox_change(gh: Any, pulls: str, number: int, sha: str, env: Mapping[str, str],
                                   method: str = "squash") -> None:
    """Refuse to merge a PR that changes ``.harbor/``, or whose diff cannot be read (fail closed).

    The base and head come from GitHub as full SHAs, never from local refs a
    builder could forge (``git tag origin/main HEAD``). ``sha`` must be the PR's
    current head. The git dir and fetch URL come from Harbor (``HARBOR_GIT_DIR``,
    ``HARBOR_GIT_FETCH_URL``); without them the check falls back to the checkout
    it runs in and does not fetch.
    """

    from harbor.device_proof import builder_sandbox_change, builder_sandbox_refusal, main_git_dir
    pr = gh.request("GET", f"{pulls}/{number}") or {}
    head = str((pr.get("head") or {}).get("sha") or "")
    base = str((pr.get("base") or {}).get("sha") or "")
    if not head or head != sha:
        raise GitHubRestError(f"refusing to merge PR #{number}: --sha {sha} is not the PR's current head {head or '(unknown)'}")
    git_dir = env.get("HARBOR_GIT_DIR") or main_git_dir(os.getcwd())
    # The same strict rule as Client: once Harbor names a variable, only it.
    from harbor.github_token import token_name
    try:
        name = token_name(env.get("HARBOR_GITHUB_TOKEN_ENV"), env)
    except ValueError as exc:  # the message never echoes the value
        raise GitHubRestError(str(exc)) from None
    token = env[name].strip() if name else None
    why: list[str] = []
    facts: dict[str, Any] = {}
    change = builder_sandbox_change(git_dir, head, base, fetch_url=env.get("HARBOR_GIT_FETCH_URL"),
                                    token=token, reasons=why, facts=facts)
    reason = builder_sandbox_refusal(change)
    if reason:
        detail = f" ({'; '.join(why)})" if why else ""
        raise GitHubRestError(f"refusing to merge PR #{number}: {reason}{detail}")
    if method == "rebase" and facts.get("harbor_tracked") is not False:
        # A rebase replays commits with rename detection, which can land an edit to another
        # path in .harbor/; Harbor does not model that, so it only rebases when .harbor/ is untracked.
        raise GitHubRestError(f"refusing to merge PR #{number}: {REBASE_REFUSED}")


def _guard_api_call(method: str, path: str, body: str | None, repository: str | None) -> None:
    """Hold the ``api`` escape hatch to Harbor's write allowlist (harbor.github_api_policy)."""

    from harbor.github_api_policy import ApiRefused, check_api_call
    try:
        check_api_call(method, path, body, repository)
    except ApiRefused as exc:
        raise GitHubRestError(f"refusing api call: {exc}") from None


def run(argv: Sequence[str], env: Mapping[str, str] | None = None, client: Client | None = None) -> Any:
    environ = dict(os.environ if env is None else env)
    parser = argparse.ArgumentParser(prog="harbor.github_rest", description=__doc__.splitlines()[0])
    parser.add_argument("--repo")
    sub = parser.add_subparsers(dest="op", required=True)
    view = sub.add_parser("pr-view"); view.add_argument("number", type=int)
    create = sub.add_parser("pr-create")
    create.add_argument("--head", required=True); create.add_argument("--base", required=True)
    create.add_argument("--title", required=True); create.add_argument("--body-file")
    create.add_argument("--draft", action="store_true")
    edit = sub.add_parser("pr-edit"); edit.add_argument("number", type=int)
    edit.add_argument("--title"); edit.add_argument("--body-file")
    comment = sub.add_parser("pr-comment"); comment.add_argument("number", type=int)
    comment.add_argument("--body-file", required=True)
    checks = sub.add_parser("pr-checks"); checks.add_argument("number", type=int)
    merge = sub.add_parser("pr-merge"); merge.add_argument("number", type=int)
    merge.add_argument("--sha", required=True)
    merge.add_argument("--method", choices=("squash", "merge", "rebase"), default="squash")
    merge.add_argument("--subject"); merge.add_argument("--body-file")
    api = sub.add_parser("api"); api.add_argument("method"); api.add_argument("path")
    api.add_argument("--input", help="JSON request body file, or - for stdin")
    args = parser.parse_args(list(argv))
    gh = client or Client(environ)
    if args.op == "api":
        body = _read(args.input)
        _guard_api_call(args.method, args.path, body, _repo(args, environ))
        return gh.request(args.method, args.path, body)
    repo = _repo(args, environ)
    pulls = f"/repos/{repo}/pulls"
    if args.op == "pr-view":
        return _pr_summary(gh.request("GET", f"{pulls}/{args.number}"))
    if args.op == "pr-create":
        payload = {"title": args.title, "head": args.head, "base": args.base,
                   "body": _read(args.body_file) or "", "draft": args.draft}
        return _pr_summary(gh.request("POST", pulls, payload))
    if args.op == "pr-edit":
        payload = {k: v for k, v in {"title": args.title, "body": _read(args.body_file)}.items() if v is not None}
        if not payload:
            raise GitHubRestError("pr-edit needs --title and/or --body-file")
        return _pr_summary(gh.request("PATCH", f"{pulls}/{args.number}", payload))
    if args.op == "pr-comment":
        result = gh.request("POST", f"/repos/{repo}/issues/{args.number}/comments", {"body": _read(args.body_file)})
        return {"id": result.get("id"), "url": result.get("html_url")}
    if args.op == "pr-checks":
        sha = gh.request("GET", f"{pulls}/{args.number}")["head"]["sha"]
        runs = gh.request("GET", f"/repos/{repo}/commits/{sha}/check-runs?per_page=100")
        status = gh.request("GET", f"/repos/{repo}/commits/{sha}/status")
        return {
            "head_sha": sha,
            "check_runs": [{"name": r.get("name"), "status": r.get("status"), "conclusion": r.get("conclusion")}
                           for r in (runs or {}).get("check_runs", [])],
            # GitHub reports "pending" for a commit with no legacy statuses at all;
            # the count lets a reader tell "none reported" from "still running".
            "combined_status": (status or {}).get("state"),
            "combined_status_count": (status or {}).get("total_count", 0),
        }
    _refuse_builder_sandbox_change(gh, pulls, args.number, args.sha, environ, args.method)
    payload = {"sha": args.sha, "merge_method": args.method}
    if args.subject:
        payload["commit_title"] = args.subject
    if args.body_file:
        payload["commit_message"] = _read(args.body_file)
    return gh.request("PUT", f"{pulls}/{args.number}/merge", payload)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        result = run(sys.argv[1:] if argv is None else argv)
    except (GitHubRestError, ValueError, OSError) as exc:
        print(f"harbor.github_rest: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

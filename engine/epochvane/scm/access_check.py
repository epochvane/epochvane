import tempfile
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from epochvane.config.secrets import SecretResolver, env_name
from epochvane.events import Redactor
from epochvane.resources.base import Model, SecretRef
from epochvane.resources.project import Repository

from .access import access_env
from .change_requests import run_cli
from .git import Git, GitError
from .pull_requests import repository_location

_NAMES = {"GitHub": "pull requests", "GitLab": "merge requests"}
_LOGINS = {"GitHub": "gh auth login", "GitLab": "glab auth login"}
_CHECK_SCOPES = {
    "GitHub": "Checks, Commit statuses and Actions: read",
    "GitLab": "Pipelines: read (or the read_api scope)",
}


class AccessResult(Model):
    step: str
    status: Literal["ok", "warning", "failed"]
    detail: str = ""
    fix: str = ""


async def check_access(
    repository: Repository, secrets: SecretResolver
) -> AsyncIterator[AccessResult]:
    """Try what a run does with the repository, changing nothing in it."""
    ref = repository.credentials_ref
    try:
        env = access_env(repository, secrets)
    except GitError as error:
        yield _failed("credentials", error, "or remove credentialsRef to use the machine's logins")
        return
    own = f"{env_name(SecretRef(name=ref.name, key='token'))}" if ref else ""
    login = f"token from {own}" if ref else "this machine's logins"
    yield AccessResult(step="credentials", status="ok", detail=login)

    git = Git().with_env({"GIT_TERMINAL_PROMPT": "0", **env})
    with tempfile.TemporaryDirectory(prefix="epochvane-access-") as scratch:
        try:
            clone = await git.shallow(repository.url, repository.default_branch, Path(scratch))
        except GitError as error:
            yield _failed("clone", error, _git_fix(repository, own, "read"))
            return
        yield AccessResult(step="clone", status="ok", detail=repository.default_branch)
        try:
            await git.can_push(clone, "epochvane/access-check")
        except GitError as error:
            yield _failed("push", error, _git_fix(repository, own, "write"))
        else:
            yield AccessResult(step="push", status="ok", detail="dry run, nothing pushed")

    if repository.provider == "Git":
        return
    name = _NAMES[repository.provider]
    try:
        await _list(repository, env)
    except GitError as error:
        yield _failed(name, error, _cli_fix(repository, own))
    else:
        yield AccessResult(step=name, status="ok", detail="can read; opening one is not tried here")
        try:
            await _checks(repository, env)
        except GitError as error:
            yield AccessResult(
                step="check results",
                status="warning",
                detail=_line(error),
                fix=f"status is shown without check results; to add them, give {own or 'the login'}"
                f" {_CHECK_SCOPES[repository.provider]}",
            )
        else:
            yield AccessResult(step="check results", status="ok")
    if ref:
        try:
            await _list(repository, {})
        except GitError as error:
            yield AccessResult(
                step="machine login",
                status="warning",
                detail=_line(error),
                fix=f"runs and chat status do not need this, but tools using this machine's own "
                f"login, such as Paseo's {name} panel, cannot see the repository; run "
                f"`{_LOGINS[repository.provider]}` with an account or token that can",
            )
        else:
            yield AccessResult(step="machine login", status="ok", detail=f"can read {name} too")


async def _list(repository: Repository, env: Mapping[str, str]) -> None:
    host, path = repository_location(repository.url)
    if repository.provider == "GitHub":
        command = ("gh", "pr", "list", "--repo", f"{host}/{path}", "--limit", "1")
    else:
        command = ("glab", "mr", "list", "--repo", f"https://{host}/{path}", "--per-page", "1")
    await run_cli(command, env)


async def _checks(repository: Repository, env: Mapping[str, str]) -> None:
    host, path = repository_location(repository.url)
    branch = quote(repository.default_branch, safe="")
    if repository.provider == "GitHub":
        for kind in ("check-runs", "status"):
            endpoint = f"repos/{path}/commits/{branch}/{kind}?per_page=1"
            await run_cli(("gh", "api", "--hostname", host, "--silent", endpoint), env)
        return
    endpoint = f"projects/{quote(path, safe='')}/pipelines?per_page=1"
    await run_cli(("glab", "api", "--hostname", host, endpoint), env)


def _git_fix(repository: Repository, own: str, need: str) -> str:
    if not repository.url.startswith("https://"):
        return f"add this user's SSH key to the repository with {need} access"
    who = own or "a token named by credentialsRef, or this machine's git login,"
    return f"give {who} {need} access to the repository's contents"


def _cli_fix(repository: Repository, own: str) -> str:
    if own:
        return f"give {own} read and write access to the repository's {_NAMES[repository.provider]}"
    return (
        f"run `{_LOGINS[repository.provider]}` as this user, or give the project its own token "
        "with credentialsRef"
    )


def _failed(step: str, error: GitError, fix: str) -> AccessResult:
    return AccessResult(step=step, status="failed", detail=_line(error), fix=fix)


def _line(error: GitError) -> str:
    lines = [line.strip() for line in str(error).splitlines() if line.strip()]
    return Redactor().text(" ".join(lines))[:300]

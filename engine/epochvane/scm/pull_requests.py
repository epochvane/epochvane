import json
import re
from collections.abc import Mapping
from pathlib import Path

from epochvane.resources.project import Repository
from epochvane.sandboxes import run_process

from .git import GitError, Workspace


def pull_request_command(
    repository: Repository, workspace: Workspace, title: str, body: str, draft: bool
) -> list[str] | None:
    draft_flag = ["--draft"] if draft else []
    match repository.provider:
        case "GitHub":
            host, path = repository_location(repository.url)
            return [
                "gh",
                "pr",
                "create",
                *draft_flag,
                "--repo",
                f"{host}/{path}",
                "--head",
                workspace.branch,
                "--base",
                repository.default_branch,
                "--title",
                title,
                "--body",
                body,
            ]
        case "GitLab":
            host, path = repository_location(repository.url)
            return [
                "glab",
                "mr",
                "create",
                *draft_flag,
                "--repo",
                f"https://{host}/{path}",
                "--yes",
                "--source-branch",
                workspace.branch,
                "--target-branch",
                repository.default_branch,
                "--title",
                title,
                "--description",
                body,
            ]
        case _:
            return None


_SCP = re.compile(r"^(?:[^@/]+@)?(?P<host>[^:/]+):(?P<path>[^/].*)$")
_URL = re.compile(r"^[a-z+]+://(?:[^@/]+@)?(?P<host>[^:/]+)(?::\d+)?/(?P<path>.+)$")


def repository_location(url: str) -> tuple[str, str]:
    match = _URL.match(url) or _SCP.match(url)
    if match is None:
        raise GitError(f"cannot read host and path from repository url {url!r}")
    return match["host"], match["path"].removesuffix("/").removesuffix(".git")


async def find_change_request(
    repository: Repository, workspace: Workspace, env: Mapping[str, str] | None = None
) -> str | None:
    """The open change request this branch already has, or None when there is none."""
    match repository.provider:
        case "GitHub":
            host, path = repository_location(repository.url)
            command = [
                "gh",
                "pr",
                "list",
                "--repo",
                f"{host}/{path}",
                "--head",
                workspace.branch,
                "--state",
                "open",
                "--json",
                "url",
            ]
        case "GitLab":
            host, path = repository_location(repository.url)
            command = [
                "glab",
                "mr",
                "list",
                "--repo",
                f"https://{host}/{path}",
                "--source-branch",
                workspace.branch,
                "-F",
                "json",
            ]
        case _:
            return None
    result = await run_process(command, Path(workspace.path), {**(env or {}), **workspace.git_env})
    if not result.ok:
        raise GitError(f"{command[0]} failed: {result.stderr.strip()}")
    urls = _change_request_urls(result.stdout)
    return urls[-1] if urls else None


def _change_request_urls(output: str) -> list[str]:
    try:
        parsed = json.loads(output)
    except ValueError:
        return []
    if isinstance(parsed, dict):
        for value in parsed.values():
            if isinstance(value, list):
                parsed = value
                break
    if not isinstance(parsed, list):
        return []
    urls = [
        url
        for item in parsed
        if isinstance(item, dict) and (url := item.get("url") or item.get("web_url"))
    ]
    return urls or [line.strip() for line in output.splitlines() if line.strip().startswith("http")]


async def open_pull_request(
    repository: Repository,
    workspace: Workspace,
    title: str,
    body: str,
    draft: bool,
    env: Mapping[str, str] | None = None,
) -> str | None:
    command = pull_request_command(repository, workspace, title, body, draft)
    if command is None:
        return None
    result = await run_process(command, Path(workspace.path), {**(env or {}), **workspace.git_env})
    if not result.ok:
        raise GitError(f"{command[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip().splitlines()[-1]

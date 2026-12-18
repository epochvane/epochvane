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
            return [
                "gh",
                "pr",
                "create",
                *draft_flag,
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
            return [
                "glab",
                "mr",
                "create",
                *draft_flag,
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


async def open_pull_request(
    repository: Repository, workspace: Workspace, title: str, body: str, draft: bool
) -> str | None:
    command = pull_request_command(repository, workspace, title, body, draft)
    if command is None:
        return None
    result = await run_process(command, Path(workspace.path), workspace.git_env)
    if not result.ok:
        raise GitError(f"{command[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip().splitlines()[-1]

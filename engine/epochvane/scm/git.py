import asyncio
import os
from pathlib import Path

from epochvane.resources.base import Model
from epochvane.sandboxes import run_process

_IDENTITY = ("-c", "user.name=Epochvane", "-c", "user.email=epochvane@localhost")
_HARDENING = {
    "core.hooksPath": "/dev/null",
    "core.fsmonitor": "false",
    "diff.ignoreSubmodules": "all",
    "submodule.recurse": "false",
}
_HARDENING_ARGS = tuple(arg for item in _HARDENING.items() for arg in ("-c", "=".join(item)))


class GitError(RuntimeError):
    pass


class LegacyWorkspaceError(GitError):
    pass


class Workspace(Model):
    path: str
    branch: str
    base: str

    @property
    def git_dir(self) -> str:
        worktree = Path(self.path)
        return str(worktree.with_name(f"{worktree.name}.git"))

    @property
    def git_env(self) -> dict[str, str]:
        config = {
            f"GIT_CONFIG_{part}_{index}": value
            for index, item in enumerate(_HARDENING.items())
            for part, value in zip(("KEY", "VALUE"), item, strict=True)
        }
        return {
            "GIT_DIR": self.git_dir,
            "GIT_WORK_TREE": self.path,
            "GIT_CONFIG_COUNT": str(len(_HARDENING)),
            **config,
        }


CHECKPOINT_REF = "refs/epochvane/checkpoint"


class FileChange(Model):
    path: str
    added: int | None
    removed: int | None
    """None for binary files."""


class Checkpoint(Model):
    commit: str
    ref: str = CHECKPOINT_REF
    git_dir: str
    files: tuple[FileChange, ...] = ()


class Git:
    async def checkpoint(self, workspace: Workspace, message: str) -> Checkpoint | None:
        """Record the work so far as a commit on a private ref, each one building on the last,
        so a client can follow a run's changes. The branch, HEAD and what publish commits are
        untouched. Returns None when nothing changed since the previous checkpoint."""
        await self._stage(workspace)
        tree = (await self._run(workspace, "write-tree")).strip()
        try:
            parent = (await self._run(workspace, "rev-parse", "--verify", CHECKPOINT_REF)).strip()
        except GitError:
            parent = workspace.base
        if tree == (await self._run(workspace, "rev-parse", f"{parent}^{{tree}}")).strip():
            return None
        args = ("-p", parent, "-m", message, tree)
        commit = (await self._run(workspace, "commit-tree", *args, config=_IDENTITY)).strip()
        await self._run(workspace, "update-ref", CHECKPOINT_REF, commit)
        numstat = await self._run(workspace, "diff", "--numstat", workspace.base, commit)
        return Checkpoint(commit=commit, git_dir=workspace.git_dir, files=_changes(numstat))

    async def clone(self, url: str, base_branch: str, branch: str, dest: Path) -> Workspace:
        workspace = Workspace(path=str(dest), branch=branch, base="")
        if (dest / ".git").is_dir():
            raise LegacyWorkspaceError(
                f"{dest} has an in-tree .git directory from an older Epochvane whose hooks and "
                "config an agent could have altered; delete it and start the run again"
            )
        if not Path(workspace.git_dir).is_dir():
            dest.parent.mkdir(parents=True, exist_ok=True)
            clone = ("clone", "--separate-git-dir", workspace.git_dir, "--branch", base_branch)
            await self._exec(dest.parent, "clone", (*clone, url, str(dest)))
            await self._run(workspace, "checkout", "-b", branch)
        base = await self._run(workspace, "rev-parse", f"origin/{base_branch}")
        return workspace.model_copy(update={"base": base.strip()})

    async def diff(self, workspace: Workspace) -> str:
        await self._stage(workspace)
        return await self._run(workspace, "diff", "--cached", workspace.base)

    async def commit(self, workspace: Workspace, message: str) -> str | None:
        await self._stage(workspace)
        if not await self._run(workspace, "status", "--porcelain"):
            return None
        await self._run(workspace, "commit", "--no-verify", "--message", message, config=_IDENTITY)
        return (await self._run(workspace, "rev-parse", "HEAD")).strip()

    async def unpublished(self, workspace: Workspace) -> str | None:
        head = (await self._run(workspace, "rev-parse", "HEAD")).strip()
        return None if head == workspace.base else head

    async def push(self, workspace: Workspace) -> None:
        await self._run(
            workspace, "push", "--no-verify", "--set-upstream", "origin", workspace.branch
        )

    async def _stage(self, workspace: Workspace) -> None:
        nested = await asyncio.to_thread(_nested_repositories, Path(workspace.path))
        if nested:
            raise GitError(f"refusing to stage nested git repositories: {', '.join(nested)}")
        await self._run(workspace, "add", "--all")

    async def _run(
        self, workspace: Workspace, command: str, *args: str, config: tuple[str, ...] = ()
    ) -> str:
        trusted = ("--git-dir", workspace.git_dir, "--work-tree", workspace.path)
        return await self._exec(Path(workspace.path), command, (*trusted, *config, command, *args))

    async def _exec(self, cwd: Path, command: str, args: tuple[str, ...]) -> str:
        result = await run_process(("git", *_HARDENING_ARGS, *args), cwd)
        if not result.ok:
            raise GitError(f"git {command} failed: {result.stderr.strip()}")
        return result.stdout


def _changes(numstat: str) -> tuple[FileChange, ...]:
    changes = []
    for line in numstat.splitlines():
        added, removed, path = line.split("\t", 2)
        changes.append(
            FileChange(
                path=path,
                added=None if added == "-" else int(added),
                removed=None if removed == "-" else int(removed),
            )
        )
    return tuple(changes)


def _nested_repositories(worktree: Path) -> list[str]:
    return sorted(
        os.path.relpath(directory, worktree)
        for directory, dirs, files in os.walk(worktree)
        if directory != str(worktree) and ".git" in (*dirs, *files)
    )

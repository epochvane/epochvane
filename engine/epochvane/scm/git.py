import asyncio
import os
import tempfile
from collections.abc import Mapping
from copy import copy
from pathlib import Path
from typing import Literal, Self

from epochvane.resources.base import Model
from epochvane.sandboxes import ExecResult, run_process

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


class ContinuationWorkspaceError(GitError):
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
CONTINUED_REF = "refs/epochvane/continued"
PARENT_REF = "refs/epochvane/parent"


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


class BaseMerge(Model):
    status: Literal["current", "merged", "conflicts"]
    base: str
    files: tuple[str, ...] = ()


class Git:
    _env: Mapping[str, str] = {}

    def with_env(self, env: Mapping[str, str]) -> Self:
        if not env:
            return self
        bound = copy(self)
        bound._env = {**self._env, **env}
        return bound

    async def shallow(self, url: str, branch: str, dest: Path) -> Workspace:
        workspace = Workspace(path=str(dest / "tree"), branch=branch, base="")
        clone = ("clone", "--quiet", "--depth", "1", "--no-checkout", "--branch", branch)
        separate = ("--separate-git-dir", workspace.git_dir)
        await self._exec(dest, "clone", (*clone, *separate, "--", url, workspace.path))
        return workspace

    async def can_push(self, workspace: Workspace, branch: str) -> None:
        await self._run(
            workspace, "push", "--dry-run", "--no-verify", "origin", f"HEAD:refs/heads/{branch}"
        )

    async def last_checkpoint(self, workspace: Workspace) -> str:
        try:
            return (await self._run(workspace, "rev-parse", "--verify", CHECKPOINT_REF)).strip()
        except GitError:
            return workspace.base

    async def checkpoint(self, workspace: Workspace, message: str) -> Checkpoint | None:
        """Record the work so far as a commit on a private ref, each one building on the last,
        so a client can follow a run's changes. The branch, HEAD and what publish commits are
        untouched. Returns None when nothing changed since the previous checkpoint."""
        if await self.merging(workspace):
            return None
        await self._stage(workspace)
        tree = (await self._run(workspace, "write-tree")).strip()
        parent = await self.last_checkpoint(workspace)
        if tree == (await self._run(workspace, "rev-parse", f"{parent}^{{tree}}")).strip():
            return None
        args = ("-p", parent, "-m", message, tree)
        commit = (await self._run(workspace, "commit-tree", *args, config=_IDENTITY)).strip()
        await self._run(workspace, "update-ref", CHECKPOINT_REF, commit)
        numstat = await self._run(workspace, "diff", "--numstat", workspace.base, commit)
        return Checkpoint(commit=commit, git_dir=workspace.git_dir, files=_changes(numstat))

    async def merging(self, workspace: Workspace) -> bool:
        return await self._has_ref(workspace, "MERGE_HEAD")

    async def _is_ancestor(self, workspace: Workspace, old: str, new: str) -> bool:
        try:
            await self._run(workspace, "merge-base", "--is-ancestor", old, new)
        except GitError:
            return False
        return True

    async def merge_base(self, workspace: Workspace, base_branch: str) -> BaseMerge:
        if not await self.merging(workspace):
            remote = f"refs/remotes/origin/{base_branch}"
            await self._run(
                workspace,
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/heads/{base_branch}:{remote}",
            )
            base = (await self._run(workspace, "rev-parse", remote)).strip()
            if await self._is_ancestor(workspace, base, "HEAD"):
                if (
                    await self._has_ref(workspace, "HEAD^2")
                    and (await self._run(workspace, "rev-parse", "HEAD^2")).strip() == base
                ):
                    return BaseMerge(status="merged", base=base)
                return BaseMerge(status="current", base=base)
            try:
                await self._run(
                    workspace,
                    "merge",
                    "--no-ff",
                    "--no-commit",
                    base,
                    config=(
                        *_IDENTITY,
                        "-c",
                        "rerere.enabled=false",
                        "-c",
                        "merge.conflictStyle=merge",
                    ),
                )
            except GitError:
                if not await self.merging(workspace):
                    raise
        base = (await self._run(workspace, "rev-parse", "MERGE_HEAD")).strip()
        raw = await self._run(workspace, "diff", "--name-only", "-z", "--diff-filter=U")
        files = tuple(path for path in raw.split("\0") if path)
        if files:
            return BaseMerge(status="conflicts", base=base, files=files)
        await self._conclude_merge(workspace, base_branch)
        return BaseMerge(status="merged", base=base)

    async def commit_merge(
        self, workspace: Workspace, base_branch: str, files: tuple[str, ...]
    ) -> BaseMerge:
        if not await self.merging(workspace):
            if await self._has_ref(workspace, "HEAD^2"):
                return BaseMerge(
                    status="merged",
                    base=(await self._run(workspace, "rev-parse", "HEAD^2")).strip(),
                )
            raise GitError("no merge is in progress")
        base = (await self._run(workspace, "rev-parse", "MERGE_HEAD")).strip()
        await self._stage(workspace)
        remaining: tuple[str, ...] = ()
        if files:
            result = await run_process(
                (
                    "git",
                    *_HARDENING_ARGS,
                    "--git-dir",
                    workspace.git_dir,
                    "--work-tree",
                    workspace.path,
                    "grep",
                    "--cached",
                    "-I",
                    "-l",
                    "-z",
                    "-E",
                    "^(<<<<<<<|>>>>>>>)( |$)",
                    "--",
                    *(f":(literal){f}" for f in files),
                ),
                Path(workspace.path),
            )
            if result.exit_code == 1:
                remaining = ()
            elif result.exit_code != 0:
                raise GitError(f"git grep failed: {result.stderr.strip()}")
            else:
                remaining = tuple(path for path in result.stdout.split("\0") if path)
        if remaining:
            return BaseMerge(status="conflicts", base=base, files=remaining)
        await self._conclude_merge(workspace, base_branch)
        return BaseMerge(status="merged", base=base)

    async def _conclude_merge(self, workspace: Workspace, base_branch: str) -> None:
        await self._stage(workspace)
        await self._run(
            workspace,
            "commit",
            "--no-verify",
            "--message",
            f"Merge {base_branch} into {workspace.branch}",
            config=_IDENTITY,
        )

    async def checkpoint_merge(self, workspace: Workspace) -> Checkpoint | None:
        if not await self._has_ref(workspace, CHECKPOINT_REF) or await self._is_ancestor(
            workspace, CHECKPOINT_REF, "HEAD"
        ):
            head = (await self._run(workspace, "rev-parse", "HEAD")).strip()
            await self._run(workspace, "update-ref", CHECKPOINT_REF, "HEAD")
            numstat = await self._run(workspace, "diff", "--numstat", workspace.base, "HEAD")
            return Checkpoint(commit=head, git_dir=workspace.git_dir, files=_changes(numstat))
        return await self.checkpoint(workspace, f"epochvane: update {workspace.branch}")

    async def advance_to_checkpoint(self, workspace: Workspace) -> None:
        """Move the run's branch onto its checkpoint chain, so a worktree that followed the
        checkpoints can fast-forward to what is published."""
        if not await self._has_ref(workspace, CHECKPOINT_REF):
            return
        head = await self._run(workspace, "rev-parse", "HEAD^{tree}")
        checkpoint = await self._run(workspace, "rev-parse", f"{CHECKPOINT_REF}^{{tree}}")
        if head == checkpoint:
            return
        try:
            await self._run(workspace, "merge-base", "--is-ancestor", "HEAD", CHECKPOINT_REF)
        except GitError:
            return
        await self._run(workspace, "update-ref", f"refs/heads/{workspace.branch}", CHECKPOINT_REF)

    async def clone(self, url: str, base_branch: str, branch: str, dest: Path) -> Workspace:
        workspace = await self._clone(url, base_branch, dest)
        try:
            (await self._run(workspace, "rev-parse", "--verify", f"refs/heads/{branch}")).strip()
        except GitError:
            await self._run(workspace, "checkout", "-b", branch)
        else:
            await self._run(workspace, "checkout", branch)
        base = await self._run(workspace, "rev-parse", f"origin/{base_branch}")
        return workspace.model_copy(update={"branch": branch, "base": base.strip()})

    async def continue_from(
        self, url: str, base_branch: str, parent: Workspace, dest: Path
    ) -> Workspace:
        """Start from the parent run's work: its branch and latest checkpoint. The branch stays
        on the parent's head so publishing only ever adds this run's own commits; the
        checkpoint's files are loaded into the working tree without moving HEAD onto the
        internal checkpoint commit, and the base stays the parent's original base, so the diff
        is cumulative across the chain. The checkpoint ref is left pointing at the parent's
        last checkpoint, so this run's first checkpoint chains onto it."""
        workspace = await self._clone(url, base_branch, dest)
        try:
            await self._run(workspace, "rev-parse", "--verify", CONTINUED_REF)
        except GitError:
            pass
        else:
            return Workspace(path=str(dest), branch=parent.branch, base=parent.base)
        if not Path(parent.git_dir).is_dir():
            raise ContinuationWorkspaceError(
                f"the run this continues left no workspace on this worker ({parent.git_dir} "
                "is gone); its work is only reachable through the published branch, so start a "
                "fresh run from it instead"
            )
        await self._fetch_parent(workspace, parent)
        try:
            head = (await self._run(workspace, "rev-parse", "--verify", PARENT_REF)).strip()
        except GitError as error:
            raise ContinuationWorkspaceError(
                f"cannot continue {parent.branch}: the run's branch is missing from its own "
                "workspace and nothing was published to fall back on; start a fresh run "
                "instead"
            ) from error
        try:
            checkpoint = (
                await self._run(workspace, "rev-parse", "--verify", CHECKPOINT_REF)
            ).strip()
        except GitError:
            checkpoint = head
        remote = f"origin/{parent.branch}"
        try:
            await self._run(workspace, "rev-parse", "--verify", remote)
        except GitError:
            pass
        else:
            try:
                await self._exec(
                    Path(workspace.path),
                    "merge-base",
                    ("--git-dir", workspace.git_dir, "merge-base", "--is-ancestor", remote, head),
                )
            except GitError:
                raise ContinuationWorkspaceError(
                    f"the published branch {parent.branch} has commits the run this continues "
                    "did not make; refuse to build on it"
                ) from None
        await self._run(workspace, "checkout", "--force", "-B", parent.branch, head)
        await self._run(workspace, "read-tree", "-u", "--reset", checkpoint)
        await self._run(workspace, "update-ref", CONTINUED_REF, checkpoint)
        await self._run(workspace, "update-ref", "-d", PARENT_REF)
        return Workspace(path=str(dest), branch=parent.branch, base=parent.base)

    async def _clone(self, url: str, base_branch: str, dest: Path) -> Workspace:
        workspace = Workspace(path=str(dest), branch=base_branch, base="")
        if (dest / ".git").is_dir():
            raise LegacyWorkspaceError(
                f"{dest} has an in-tree .git directory from an older Epochvane whose hooks and "
                "config an agent could have altered; delete it and start the run again"
            )
        if not Path(workspace.git_dir).is_dir():
            dest.parent.mkdir(parents=True, exist_ok=True)
            clone = ("clone", "--separate-git-dir", workspace.git_dir, "--branch", base_branch)
            await self._exec(dest.parent, "clone", (*clone, url, str(dest)))
        return workspace

    async def _fetch_parent(self, workspace: Workspace, parent: Workspace) -> None:
        refspecs = [f"+{parent.branch}:{PARENT_REF}"]
        try:
            await self._exec(
                Path(parent.git_dir),
                "rev-parse",
                ("--git-dir", parent.git_dir, "rev-parse", "--verify", CHECKPOINT_REF),
            )
            refspecs.append(f"+{CHECKPOINT_REF}:{CHECKPOINT_REF}")
        except GitError:
            pass
        try:
            await self._exec(
                Path(workspace.path),
                "fetch",
                (
                    "--git-dir",
                    workspace.git_dir,
                    "fetch",
                    "--no-tags",
                    parent.git_dir,
                    *refspecs,
                ),
            )
        except GitError:
            if not await self._has_ref(parent, f"refs/heads/{parent.branch}"):
                raise ContinuationWorkspaceError(
                    f"cannot continue {parent.branch}: the run's branch is missing from its own "
                    "workspace and nothing was published to fall back on; start a fresh run "
                    "instead"
                ) from None
            raise

    async def _has_ref(self, workspace: Workspace, ref: str) -> bool:
        try:
            await self._exec(
                Path(workspace.path),
                "rev-parse",
                ("--git-dir", workspace.git_dir, "rev-parse", "--verify", ref),
            )
        except GitError:
            return False
        return True

    async def diff(self, workspace: Workspace, since: str | None = None) -> str:
        await self._stage(workspace)
        return await self._run(workspace, "diff", "--cached", since or workspace.base)

    async def changes(self, workspace: Workspace) -> tuple[FileChange, ...]:
        await self._stage(workspace)
        return _changes(await self._run(workspace, "diff", "--cached", "--numstat", workspace.base))

    async def commit(self, workspace: Workspace, message: str) -> str | None:
        if await self.merging(workspace):
            raise GitError("a merge with the base branch is still in progress")
        await self._stage(workspace)
        if not await self._run(workspace, "status", "--porcelain"):
            return None
        await self._run(workspace, "commit", "--no-verify", "--message", message, config=_IDENTITY)
        return (await self._run(workspace, "rev-parse", "HEAD")).strip()

    async def unpublished(self, workspace: Workspace) -> str | None:
        head = (await self._run(workspace, "rev-parse", "HEAD")).strip()
        return None if head == workspace.base else head

    async def branch_pushed(self, workspace: Workspace) -> bool:
        return await self._has_ref(workspace, f"origin/{workspace.branch}")

    async def has_foreign_commits(self, url: str, base_branch: str, branch: str) -> bool:
        base_ref, branch_ref = f"refs/heads/{base_branch}", f"refs/heads/{branch}"
        with tempfile.TemporaryDirectory(prefix="epochvane-branch-") as scratch:
            cwd = Path(scratch)
            listed = await self._exec(
                cwd, "ls-remote", ("ls-remote", "--", url, base_ref, branch_ref)
            )
            heads = {}
            for line in listed.stdout.splitlines():
                commit, ref = line.split("\t", 1)
                heads[ref] = commit
            if branch_ref not in heads or heads[branch_ref] == heads.get(base_ref):
                return False
            git_dir = str(cwd / "check.git")
            await self._exec(cwd, "init", ("init", "--quiet", "--bare", git_dir))
            refspecs = (f"+{base_ref}:refs/epochvane/base", f"+{branch_ref}:refs/epochvane/branch")
            fetch = ("--git-dir", git_dir, "fetch", "--quiet", "--no-tags", "--", url, *refspecs)
            await self._exec(cwd, "fetch", fetch)
            count = ("--git-dir", git_dir, "rev-list", "--count")
            outside = await self._exec(
                cwd, "rev-list", (*count, "refs/epochvane/base..refs/epochvane/branch")
            )
            return outside.stdout.strip() != "0"

    async def push(self, workspace: Workspace) -> None:
        await self._run(
            workspace,
            "push",
            "--no-verify",
            "--set-upstream",
            "origin",
            f"refs/heads/{workspace.branch}:refs/heads/{workspace.branch}",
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
        return (
            await self._exec(Path(workspace.path), command, (*trusted, *config, command, *args))
        ).stdout

    async def _exec(self, cwd: Path, command: str, args: tuple[str, ...]) -> ExecResult:
        result = await run_process(("git", *_HARDENING_ARGS, *args), cwd, self._env)
        if not result.ok:
            raise GitError(f"git {command} failed: {result.stderr.strip()}")
        return result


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

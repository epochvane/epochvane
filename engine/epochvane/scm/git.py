from pathlib import Path

from epochvane.resources.base import Model
from epochvane.sandboxes import run_process

_IDENTITY = ("-c", "user.name=Epochvane", "-c", "user.email=epochvane@localhost")


class GitError(RuntimeError):
    pass


class Workspace(Model):
    path: str
    branch: str
    base: str


class Git:
    async def clone(self, url: str, base_branch: str, branch: str, dest: Path) -> Workspace:
        if not (dest / ".git").is_dir():
            dest.parent.mkdir(parents=True, exist_ok=True)
            await self._run(dest.parent, "clone", "--branch", base_branch, url, str(dest))
            await self._run(dest, "checkout", "-b", branch)
        base = await self._run(dest, "rev-parse", f"origin/{base_branch}")
        return Workspace(path=str(dest), branch=branch, base=base.strip())

    async def diff(self, workspace: Workspace) -> str:
        path = Path(workspace.path)
        await self._run(path, "add", "--all")
        return await self._run(path, "diff", "--cached", workspace.base)

    async def commit(self, workspace: Workspace, message: str) -> str | None:
        path = Path(workspace.path)
        await self._run(path, "add", "--all")
        if not await self._run(path, "status", "--porcelain"):
            return None
        await self._run(path, *_IDENTITY, "commit", "--message", message)
        return (await self._run(path, "rev-parse", "HEAD")).strip()

    async def push(self, workspace: Workspace) -> None:
        await self._run(Path(workspace.path), "push", "--set-upstream", "origin", workspace.branch)

    async def _run(self, cwd: Path, *args: str) -> str:
        result = await run_process(("git", *args), cwd)
        if not result.ok:
            raise GitError(f"git {args[0]} failed: {result.stderr.strip()}")
        return result.stdout

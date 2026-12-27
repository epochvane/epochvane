from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import timedelta
from typing import Protocol

from epochvane.resources.base import Model


class SandboxRequest(Model):
    template: str
    run: str
    step: str
    workspace: str
    read_only_paths: tuple[str, ...] = ()
    state_path: str | None = None
    attachments_path: str | None = None

    @property
    def name(self) -> str:
        return f"{self.run}-{self.step}"


class Sandbox(Model):
    name: str
    template: str
    workspace: str
    state: str | None = None
    attachments: str | None = None


class ExecResult(Model):
    exit_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


class SandboxProvider(Protocol):
    async def claim(self, request: SandboxRequest) -> Sandbox: ...

    async def exec(
        self,
        sandbox: Sandbox,
        argv: Sequence[str],
        env: Mapping[str, str] | None = None,
        timeout: timedelta | None = None,
        on_line: Callable[[str], Awaitable[None]] | None = None,
    ) -> ExecResult: ...

    async def release(self, sandbox: Sandbox) -> None: ...

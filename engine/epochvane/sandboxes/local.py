from collections.abc import Mapping, Sequence
from datetime import timedelta
from pathlib import Path

from .process import LineHandler, run_process
from .provider import ExecResult, Sandbox, SandboxRequest


class LocalSandboxProvider:
    async def claim(self, request: SandboxRequest) -> Sandbox:
        if not Path(request.workspace).is_dir():
            raise FileNotFoundError(request.workspace)
        return Sandbox(
            name=request.name,
            template=request.template,
            workspace=request.workspace,
            state=request.state_path,
            attachments=request.attachments_path,
        )

    async def exec(
        self,
        sandbox: Sandbox,
        argv: Sequence[str],
        env: Mapping[str, str] | None = None,
        timeout: timedelta | None = None,
        on_line: LineHandler | None = None,
    ) -> ExecResult:
        return await run_process(argv, Path(sandbox.workspace), env, timeout, on_line)

    async def release(self, sandbox: Sandbox) -> None:
        return None

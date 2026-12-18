from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal, Protocol

from epochvane.resources.models import AgentModelSpec, ModelProviderSpec
from epochvane.sandboxes import ExecResult, LineHandler, Sandbox


class Shell(Protocol):
    async def __call__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str] | None = None,
        timeout: timedelta | None = None,
        on_line: LineHandler | None = None,
    ) -> ExecResult: ...


class RuntimeFailure(RuntimeError):
    pass


@dataclass(frozen=True)
class AgentActivity:
    kind: Literal["text", "tool"]
    message: str


ActivityHandler = Callable[[AgentActivity], Awaitable[None]]


async def _ignore(_: AgentActivity) -> None:
    return None


@dataclass(frozen=True)
class AgentRequest:
    role: str
    prompt: str
    read_only: bool
    model: AgentModelSpec
    provider: ModelProviderSpec
    endpoint: str
    token: str | None
    timeout: timedelta
    on_activity: ActivityHandler = _ignore

    def __repr__(self) -> str:
        return f"AgentRequest(role={self.role!r}, model={self.model.model!r})"


@dataclass(frozen=True)
class AgentReply:
    text: str
    session_id: str | None = None


class RuntimeAdapter(Protocol):
    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply: ...

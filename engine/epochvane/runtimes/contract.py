import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from enum import StrEnum
from typing import Any, Literal, Protocol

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


class FailureKind(StrEnum):
    TIMEOUT = "timeout"
    EMPTY_REPLY = "empty_reply"
    MODEL_ERROR = "model_error"
    RUNTIME_CRASH = "runtime_crash"
    INFRASTRUCTURE = "infrastructure"
    INVALID_REPLY = "invalid_reply"


class RuntimeFailure(RuntimeError):
    def __init__(
        self,
        message: str,
        kind: FailureKind = FailureKind.RUNTIME_CRASH,
        *,
        retryable: bool = True,
        diagnostic: str = "",
        session_id: str | None = None,
        retry_after: timedelta | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable
        self.diagnostic = diagnostic
        self.session_id = session_id
        self.retry_after = retry_after
        """When the runtime knows how long to wait, such as for a usage limit to reset."""


class TrafficProbe(Protocol):
    last: float | None
    in_flight: int


class Liveness:
    def __init__(self, traffic: TrafficProbe | None = None) -> None:
        self.started = self.output = time.monotonic()
        self.heard = False
        self.trail: Callable[[], str] = str
        self.session: str | None = None
        self._traffic = traffic

    def saw_output(self) -> None:
        self.output = time.monotonic()
        self.heard = True

    def quiet(self) -> float:
        return time.monotonic() - self.output

    def idle(self) -> float:
        traffic = self._traffic.last if self._traffic and self._traffic.last else 0.0
        return time.monotonic() - max(self.output, traffic)

    def describe(self) -> str:
        quiet = f"no runtime output for {self.quiet():.0f}s"
        if self._traffic is None:
            return quiet
        if self._traffic.last is None:
            return f"{quiet}, no model traffic"
        since = time.monotonic() - self._traffic.last
        return f"{quiet}, model traffic {since:.0f}s ago, {self._traffic.in_flight} in flight"


async def watched[T](call: Awaitable[T], liveness: Liveness, stall: timedelta) -> T:
    task = asyncio.ensure_future(call)
    try:
        while not task.done():
            remaining = stall.total_seconds() - liveness.idle()
            if remaining <= 0:
                message = f"stalled: no model traffic or runtime output for {stall}"
                diagnostic = "\n".join(filter(None, [liveness.describe(), liveness.trail()]))
                raise RuntimeFailure(
                    message,
                    FailureKind.TIMEOUT,
                    diagnostic=diagnostic,
                    session_id=liveness.session,
                )
            await asyncio.wait({task}, timeout=remaining)
        return await task
    finally:
        if not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


@dataclass(frozen=True)
class AgentActivity:
    kind: Literal["text", "tool", "thinking"]
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    """For a tool: what a client needs to show it, such as an edit's diff or a command's output."""


ActivityHandler = Callable[[AgentActivity], Awaitable[None]]
SessionHandler = Callable[[str], None]


async def _ignore(_: AgentActivity) -> None:
    return None


def _forget(_: str) -> None:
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
    stall_timeout: timedelta | None = None
    session_id: str | None = None
    liveness: Liveness = field(default_factory=Liveness)
    on_activity: ActivityHandler = _ignore
    on_session: SessionHandler = _forget

    def __repr__(self) -> str:
        return f"AgentRequest(role={self.role!r}, model={self.model.model!r})"


@dataclass(frozen=True)
class AgentUsage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0


@dataclass(frozen=True)
class AgentReply:
    text: str
    session_id: str | None = None
    usage: AgentUsage | None = None


class RuntimeAdapter(Protocol):
    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply: ...

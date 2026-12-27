import json
import time
from collections import deque
from typing import Any

from epochvane.sandboxes import Sandbox
from epochvane.sandboxes.process import TIMEOUT_EXIT_CODE

from .contract import (
    AgentActivity,
    AgentReply,
    AgentRequest,
    AgentUsage,
    FailureKind,
    RuntimeFailure,
    Shell,
)

PROVIDER_ID = "epochvane"
CONFIG_HOME = "/tmp/epochvane-opencode"
DEFAULT_OUTPUT_TOKENS = 8192
STDERR_TAIL = 1500
PROMPT_LIMIT = 120_000
"""The prompt is one command-line argument, which Linux caps at 128 KiB (MAX_ARG_STRLEN)."""

_PACKAGES = {
    "OpenAICompatible": "@ai-sdk/openai-compatible",
    "OpenAI": "@ai-sdk/openai",
    "Anthropic": "@ai-sdk/anthropic",
}
_RETRYABLE_STATUS = {408, 409, 425, 429}


class OpenCodeRuntime:
    def __init__(self, binary: str = "opencode") -> None:
        self._binary = binary

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        if request.provider.type not in _PACKAGES:
            message = f"opencode cannot use a {request.provider.type} model provider"
            raise RuntimeFailure(message, FailureKind.INFRASTRUCTURE, retryable=False)
        size = len(request.prompt.encode())
        if size > PROMPT_LIMIT:
            message = (
                f"the prompt is {size} bytes, more than the {PROMPT_LIMIT} one command-line "
                "argument can carry; shorten the request or guidance"
            )
            raise RuntimeFailure(message, FailureKind.RUNTIME_CRASH, retryable=False)
        env = {
            "OPENCODE_CONFIG_CONTENT": json.dumps(opencode_config(request, sandbox.attachments)),
            "XDG_CONFIG_HOME": CONFIG_HOME,
        }
        if sandbox.state:
            env["XDG_DATA_HOME"] = sandbox.state
        argv = [
            self._binary,
            "run",
            "--pure",
            "--thinking",
            "--format",
            "json",
            "--dir",
            sandbox.workspace,
            "--model",
            f"{PROVIDER_ID}/{request.model.model}",
            "--agent",
            "plan" if request.read_only else "build",
            *(["--session", request.session_id] if request.session_id else []),
            request.prompt,
        ]
        live = Trace(session=request.session_id)
        request.liveness.trail = lambda: live.describe(None, _elapsed(request), "")

        async def observe(line: str) -> None:
            request.liveness.saw_output()
            known = live.session
            event = live.record(line)
            if event is None:
                return
            if live.session and live.session != known:
                request.on_session(live.session)
            if activity := activity_of(event):
                await request.on_activity(activity)

        result = await shell(argv, env, request.timeout, observe)
        trace = Trace.of(result.stdout, session=live.session)
        diagnostic = trace.describe(result.exit_code, _elapsed(request), result.stderr)
        if result.exit_code == TIMEOUT_EXIT_CODE:
            message = f"opencode hit the {request.timeout} step timeout"
            raise trace.failure(message, FailureKind.TIMEOUT, diagnostic)
        if trace.errors:
            raise trace.failure(
                f"opencode error: {trace.errors[-1]}",
                FailureKind.MODEL_ERROR,
                diagnostic,
                retryable=trace.transient,
            )
        if not result.ok:
            message = f"opencode exited {result.exit_code}"
            raise trace.failure(message, FailureKind.RUNTIME_CRASH, diagnostic)
        if not trace.reply:
            raise trace.failure(trace.empty_reason(), FailureKind.EMPTY_REPLY, diagnostic)
        return AgentReply(text=trace.reply, session_id=trace.session, usage=trace.usage)


def _elapsed(request: AgentRequest) -> float:
    return time.monotonic() - request.liveness.started


def opencode_config(request: AgentRequest, attachments: str | None = None) -> dict:
    provider, model = request.provider, request.model
    options = {"baseURL": request.endpoint}
    if request.token:
        options["apiKey"] = request.token
    model_options: dict = {"tools": model.capabilities.tool_calling}
    if model.vision:
        model_options["attachment"] = True
        model_options["modalities"] = {"input": ["text", "image"], "output": ["text"]}
    if model.context_window:
        output = model.max_output_tokens or DEFAULT_OUTPUT_TOKENS
        model_options["limit"] = {"context": model.context_window, "output": output}
    mutation = "deny" if request.read_only else "allow"
    permission: dict = {"edit": mutation, "bash": mutation, "webfetch": "deny"}
    if attachments:
        permission["external_directory"] = {f"{attachments}/*": "allow"}
    return {
        "provider": {
            PROVIDER_ID: {
                "npm": _PACKAGES[provider.type],
                "options": options,
                "models": {model.model: model_options},
            }
        },
        "permission": permission,
    }


def activity_from(line: str) -> AgentActivity | None:
    event = _decode(line)
    return activity_of(event) if event else None


def activity_of(event: dict[str, Any]) -> AgentActivity | None:
    part = event.get("part") or {}
    match event.get("type"):
        case "text":
            return AgentActivity("text", part.get("text", ""))
        case "tool_use":
            state = part.get("state") or {}
            message = f"{part.get('tool')} {state.get('title') or ''}".strip()
            return AgentActivity("tool", message, tool_detail(part))
        case "reasoning" | "step_start" | "step_finish":
            return AgentActivity("thinking", "")
    return None


DIFF_LIMIT = 20_000
OUTPUT_LIMIT = 4_000
COMMAND_LIMIT = 2_000
_WORKSPACE_PREFIX = "/workspace/"


def tool_detail(part: dict[str, Any]) -> dict[str, Any]:
    """What a client needs to show one tool call: the file and diff of an edit, the command,
    exit code and output tail of a shell call. Large values are cut; the event store redacts."""
    state = part.get("state") or {}
    given = state.get("input") or {}
    meta = state.get("metadata") or {}
    detail: dict[str, Any] = {"tool": str(part.get("tool") or ""), "status": state.get("status")}
    path = given.get("filePath") or given.get("path")
    if isinstance(path, str) and path:
        detail["path"] = path.removeprefix(_WORKSPACE_PREFIX)
    filediff = meta.get("filediff") if isinstance(meta.get("filediff"), dict) else {}
    diff = meta.get("diff") or filediff.get("patch")
    if isinstance(diff, str) and diff:
        detail["diff"] = _head(diff.replace(_WORKSPACE_PREFIX, ""), DIFF_LIMIT)
    for key, name in (("additions", "added"), ("deletions", "removed")):
        if isinstance(filediff.get(key), int):
            detail[name] = filediff[key]
    command = given.get("command")
    if isinstance(command, str) and command:
        detail["command"] = _head(command, COMMAND_LIMIT)
        output = meta.get("output", state.get("output"))
        if isinstance(output, str):
            detail["output"] = _tail(output, OUTPUT_LIMIT)
        if isinstance(meta.get("exit"), int):
            detail["exitCode"] = meta["exit"]
    elif detail["tool"] == "write" and isinstance(given.get("content"), str):
        detail["content"] = _head(given["content"], DIFF_LIMIT)
    if state.get("status") == "error" and isinstance(state.get("error"), str):
        detail["error"] = _tail(state["error"], OUTPUT_LIMIT)
    return detail


def _head(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n… (cut, {len(text) - limit} more characters)"


def _tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"… ({len(text) - limit} characters cut)\n{text[-limit:]}"


def parse_events(stream: str) -> AgentReply:
    trace = Trace.of(stream)
    if trace.errors:
        raise trace.failure(f"opencode error: {trace.errors[-1]}", FailureKind.MODEL_ERROR, "")
    if not trace.reply:
        raise trace.failure(trace.empty_reason(), FailureKind.EMPTY_REPLY, "")
    return AgentReply(text=trace.reply, session_id=trace.session, usage=trace.usage)


class Trace:
    def __init__(self, session: str | None = None) -> None:
        self.usage: AgentUsage | None = None
        self.session = session
        self.types: deque[str] = deque(maxlen=12)
        self.errors: list[str] = []
        self.transient = True
        self.finish: str | None = None
        self._texts: list[str] = []

    @classmethod
    def of(cls, stream: str, session: str | None = None) -> "Trace":
        trace = cls(session)
        for line in stream.splitlines():
            trace.record(line)
        return trace

    @property
    def reply(self) -> str:
        return "".join(self._texts)

    def record(self, line: str) -> dict[str, Any] | None:
        event = _decode(line)
        if event is None:
            return None
        kind = str(event.get("type"))
        self.types.append(kind)
        self.session = event.get("sessionID") or self.session
        part = event.get("part") or {}
        match kind:
            case "step_start":
                self._texts = []
            case "text":
                self._texts.append(part.get("text", ""))
            case "step_finish":
                self.finish = part.get("reason") or self.finish
                if isinstance(part.get("tokens"), dict):
                    tokens = part["tokens"]
                    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                    current = self.usage or AgentUsage()
                    self.usage = AgentUsage(
                        input=current.input + _int(tokens.get("input")),
                        output=current.output
                        + _int(tokens.get("output"))
                        + _int(tokens.get("reasoning")),
                        cache_read=current.cache_read + _int(cache.get("read")),
                        cache_write=current.cache_write + _int(cache.get("write")),
                    )
            case "error":
                error = event.get("error")
                if not isinstance(error, dict):
                    error = {"data": {"message": str(error)}}
                self.errors.append(_describe_error(error))
                self.transient = self.transient and _transient(error)
        return event

    def empty_reason(self) -> str:
        if self.finish == "length":
            return "opencode produced no reply: the turn hit the output token limit"
        return "opencode produced no reply"

    def failure(
        self, message: str, kind: FailureKind, diagnostic: str, retryable: bool = True
    ) -> RuntimeFailure:
        return RuntimeFailure(
            message, kind, retryable=retryable, diagnostic=diagnostic, session_id=self.session
        )

    def describe(self, exit_code: int | None, elapsed: float, stderr: str) -> str:
        lines = [
            f"exit code: {'none (killed)' if exit_code is None else exit_code}",
            f"elapsed: {elapsed:.0f}s",
            f"last events: {', '.join(self.types) or 'none'}",
        ]
        if self.finish:
            lines.append(f"finish reason: {self.finish}")
        lines.extend(f"error event: {error}" for error in self.errors[-3:])
        if tail := stderr[-STDERR_TAIL:].strip():
            lines.append(f"stderr (tail):\n{tail}")
        return "\n".join(lines)


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _decode(line: str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None


def _data(error: dict[str, Any]) -> dict[str, Any]:
    data = error.get("data")
    return data if isinstance(data, dict) else {}


def _describe_error(error: dict[str, Any]) -> str:
    data = _data(error)
    status = data.get("statusCode")
    summary = f"{error.get('name') or 'error'}: {data.get('message') or json.dumps(error)}"
    return f"{summary} (status {status})"[:500] if status else summary[:500]


def _transient(error: dict[str, Any]) -> bool:
    data = _data(error)
    if isinstance(data.get("isRetryable"), bool):
        return data["isRetryable"]
    status = data.get("statusCode")
    if isinstance(status, int) and 400 <= status < 500:
        return status in _RETRYABLE_STATUS
    return True

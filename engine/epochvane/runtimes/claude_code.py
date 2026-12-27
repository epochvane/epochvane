"""Claude Code in headless mode as an agent runtime.

The agent runs `claude -p --output-format stream-json` in the sandbox and signs in with the
subscription token the provider's secret holds (`claude setup-token`), so no API key and no
model proxy are involved. The sandbox reaches Anthropic through the HTTPS proxy the worker
names, if any; that proxy is where egress is limited.
"""

import json
import re
import time
from collections import deque
from datetime import UTC, datetime, timedelta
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
from .opencode import COMMAND_LIMIT, DIFF_LIMIT, OUTPUT_LIMIT, PROMPT_LIMIT, _head, _tail

READ_TOOLS = "Read,Glob,Grep"
WRITE_TOOLS = "Read,Edit,Write,Glob,Grep"
"""No Bash for any role: the subscription token is in Claude Code's environment, and a shell
could print it. Epochvane runs validation itself."""
DENIED = "Read(//proc/**)"
"""Nor can Claude Code read a process's environment through /proc."""
STDERR_TAIL = 1500
USAGE_WAIT = timedelta(minutes=5)
"""How long to wait after a usage limit when Claude Code does not say when it resets."""
LONGEST_WAIT = timedelta(hours=6)
_WORKSPACE_PREFIX = "/workspace/"
_EXIT_CODE = re.compile(r"Exit code (\d+)")
_SIGNED_OUT = ("invalid api key", "oauth token", "authentication", "not logged in", "/login")
_LIMITED = ("usage limit", "rate limit", "rate_limit", "overloaded", "529", "429")


class ClaudeCodeRuntime:
    def __init__(self, binary: str = "claude", https_proxy: str | None = None) -> None:
        self._binary = binary
        self._https_proxy = https_proxy

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        if not request.provider.subscription:
            message = "claude-code needs a ClaudeSubscription model provider"
            raise RuntimeFailure(message, FailureKind.INFRASTRUCTURE, retryable=False)
        size = len(request.prompt.encode())
        if size > PROMPT_LIMIT:
            message = (
                f"the prompt is {size} bytes, more than the {PROMPT_LIMIT} one command-line "
                "argument can carry; shorten the request or guidance"
            )
            raise RuntimeFailure(message, FailureKind.RUNTIME_CRASH, retryable=False)
        if not request.token:
            message = "Claude Code needs the subscription token from its model provider"
            raise RuntimeFailure(message, FailureKind.INFRASTRUCTURE, retryable=False)
        tools = READ_TOOLS if request.read_only else WRITE_TOOLS
        argv = [
            self._binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            request.model.model,
            "--permission-mode",
            "dontAsk",
            "--tools",
            tools,
            "--allowedTools",
            tools,
            "--disallowedTools",
            DENIED,
            *(["--add-dir", sandbox.attachments] if sandbox.attachments else []),
            "--setting-sources",
            "user",
            "--strict-mcp-config",
            *(["--resume", request.session_id] if request.session_id else []),
            request.prompt,
        ]
        live = Trace(session=request.session_id)
        request.liveness.trail = lambda: live.describe(None, _elapsed(request), "")

        async def observe(line: str) -> None:
            request.liveness.saw_output()
            known = live.session
            activities = live.record(line)
            if live.session and live.session != known:
                request.on_session(live.session)
            for activity in activities:
                await request.on_activity(activity)

        result = await shell(argv, self._env(request, sandbox), request.timeout, observe)
        trace = Trace.of(result.stdout, session=live.session)
        diagnostic = trace.describe(result.exit_code, _elapsed(request), result.stderr)
        if result.exit_code == TIMEOUT_EXIT_CODE:
            message = f"claude hit the {request.timeout} step timeout"
            raise trace.failure(message, FailureKind.TIMEOUT, diagnostic)
        if trace.error or not result.ok:
            raise trace.failed(result.exit_code, result.stderr, diagnostic)
        if not trace.reply:
            raise trace.failure("claude produced no reply", FailureKind.EMPTY_REPLY, diagnostic)
        return AgentReply(text=trace.reply, session_id=trace.session, usage=trace.usage)

    def _env(self, request: AgentRequest, sandbox: Sandbox) -> dict[str, str]:
        env = {
            "CLAUDE_CODE_OAUTH_TOKEN": request.token or "",
            "ANTHROPIC_API_KEY": "",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
            "DISABLE_AUTOUPDATER": "1",
            "DISABLE_UPDATES": "1",
            "CLAUDE_CODE_RETRY_WATCHDOG": "1",
        }
        if sandbox.state:
            env["CLAUDE_CONFIG_DIR"] = sandbox.state
        if self._https_proxy:
            env["HTTPS_PROXY"] = env["https_proxy"] = self._https_proxy
        return env


def _elapsed(request: AgentRequest) -> float:
    return time.monotonic() - request.liveness.started


class Trace:
    """Folds Claude Code's stream-json events into the reply, the session and what went wrong."""

    def __init__(self, session: str | None = None) -> None:
        self.usage: AgentUsage | None = None
        self.session = session
        self.types: deque[str] = deque(maxlen=12)
        self.error: str | None = None
        self.limited = False
        self.resets_at: float | None = None
        self._result: str | None = None
        self._texts: list[str] = []
        self._calls: dict[str, dict[str, Any]] = {}

    @classmethod
    def of(cls, stream: str, session: str | None = None) -> "Trace":
        trace = cls(session)
        for line in stream.splitlines():
            trace.record(line)
        return trace

    @property
    def reply(self) -> str:
        return self._result if self._result is not None else "".join(self._texts)

    def record(self, line: str) -> list[AgentActivity]:
        event = _decode(line)
        if event is None:
            return []
        kind = str(event.get("type"))
        subtype = event.get("subtype")
        self.types.append(f"{kind}/{subtype}" if subtype else kind)
        self.session = event.get("session_id") or self.session
        match kind:
            case "assistant":
                return self._assistant(event)
            case "user":
                return self._user(event)
            case "system" if subtype == "api_retry":
                self._retrying(event)
            case "rate_limit_event":
                self._rate_limit(event.get("rate_limit_info") or {})
            case "result":
                self._finish(event)
        return []

    def _assistant(self, event: dict[str, Any]) -> list[AgentActivity]:
        activities = []
        for block in _content(event):
            match block.get("type"):
                case "text":
                    self._texts.append(str(block.get("text") or ""))
                    activities.append(AgentActivity("text", str(block.get("text") or "")))
                case "thinking" | "redacted_thinking":
                    activities.append(AgentActivity("thinking", ""))
                case "tool_use":
                    self._calls[str(block.get("id"))] = block
                    self._texts = []
        return activities

    def _user(self, event: dict[str, Any]) -> list[AgentActivity]:
        activities = []
        outcome = event.get("tool_use_result")
        for block in _content(event):
            if block.get("type") != "tool_result":
                continue
            call = self._calls.pop(str(block.get("tool_use_id")), None)
            if call is None:
                continue
            result = outcome if isinstance(outcome, dict) else {}
            activities.append(tool_activity(call, block, result))
        return activities

    def _retrying(self, event: dict[str, Any]) -> None:
        if str(event.get("error")) in ("rate_limit", "overloaded"):
            self.limited = True
        limit = event.get("usage_limit")
        if isinstance(limit, dict):
            self.limited = True
            self.resets_at = _epoch(limit.get("resets_at")) or self.resets_at

    def _rate_limit(self, info: dict[str, Any]) -> None:
        if info.get("status") not in (None, "allowed", "allowed_warning"):
            self.limited = True
            self.resets_at = _epoch(info.get("resetsAt")) or self.resets_at

    def _finish(self, event: dict[str, Any]) -> None:
        text = event.get("result")
        if event.get("is_error") or event.get("subtype") not in (None, "success"):
            errors = event.get("errors")
            detail = text or (errors[-1] if isinstance(errors, list) and errors else None)
            self.error = str(detail or event.get("subtype") or "claude reported an error")[:500]
            return
        if isinstance(text, str):
            self._result = text
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
            self.usage = AgentUsage(
                input=_int(usage.get("input_tokens")),
                output=_int(usage.get("output_tokens")),
                cache_read=_int(usage.get("cache_read_input_tokens")),
                cache_write=_int(usage.get("cache_creation_input_tokens")),
            )

    def failed(self, exit_code: int | None, stderr: str, diagnostic: str) -> RuntimeFailure:
        reason = self.error or f"claude exited {exit_code}"
        said = f"{reason}\n{stderr[-STDERR_TAIL:]}".lower()
        if any(sign in said for sign in _SIGNED_OUT) and not self.limited:
            message = (
                f"Claude Code is not signed in: {reason}. Make a new token with "
                "`claude setup-token` and give it to the worker"
            )
            return self.failure(message, FailureKind.MODEL_ERROR, diagnostic, retryable=False)
        if self.limited or any(sign in said for sign in _LIMITED):
            failure = self.failure(f"claude: {reason}", FailureKind.MODEL_ERROR, diagnostic)
            failure.retry_after = self.wait()
            return failure
        kind = FailureKind.MODEL_ERROR if self.error else FailureKind.RUNTIME_CRASH
        return self.failure(f"claude: {reason}", kind, diagnostic)

    def wait(self) -> timedelta:
        """How long to wait for a usage limit to reset before the same session tries again."""
        if self.resets_at is None:
            return USAGE_WAIT
        left = timedelta(seconds=self.resets_at - datetime.now(UTC).timestamp() + 30)
        return min(max(left, timedelta(minutes=1)), LONGEST_WAIT)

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
        if self.error:
            lines.append(f"error: {self.error}")
        if self.limited:
            lines.append(f"usage limited, resets at {self.resets_at or 'unknown'}")
        if tail := stderr[-STDERR_TAIL:].strip():
            lines.append(f"stderr (tail):\n{tail}")
        return "\n".join(lines)


def tool_activity(
    call: dict[str, Any], block: dict[str, Any], result: dict[str, Any]
) -> AgentActivity:
    """One finished tool call, in the same shape as OpenCode's: `<tool> <argument>` and detail."""
    name = str(call.get("name") or "tool")
    given = call.get("input") if isinstance(call.get("input"), dict) else {}
    tool = name.lower()
    failed = bool(block.get("is_error"))
    detail: dict[str, Any] = {"tool": tool, "status": "error" if failed else "completed"}
    path = given.get("file_path") or given.get("path") or result.get("filePath")
    if isinstance(path, str) and path:
        detail["path"] = _relative(path)
    patch = result.get("structuredPatch")
    if isinstance(patch, list) and patch and detail.get("path"):
        diff, added, removed = unified_diff(detail["path"], patch)
        detail.update(diff=_head(diff, DIFF_LIMIT), added=added, removed=removed)
    argument = detail.get("path") or ""
    match tool:
        case "bash":
            command = str(given.get("command") or "")
            detail["command"] = _head(command, COMMAND_LIMIT)
            output = _join(result.get("stdout"), result.get("stderr"))
            if not output and not result:
                output = _text(block.get("content"))
            detail["output"] = _tail(output, OUTPUT_LIMIT)
            code = _EXIT_CODE.search(_text(block.get("content"))) if failed else None
            detail["exitCode"] = int(code.group(1)) if code else (1 if failed else 0)
            argument = str(given.get("description") or command).splitlines()[0][:200]
        case "write" if result.get("type") == "create" and isinstance(given.get("content"), str):
            detail["content"] = _head(given["content"], DIFF_LIMIT)
            detail.pop("diff", None)
        case "grep" | "glob":
            argument = str(given.get("pattern") or "")
    if failed:
        detail["error"] = _tail(_text(block.get("content")), OUTPUT_LIMIT)
    return AgentActivity("tool", f"{tool} {argument}".strip(), detail)


def unified_diff(path: str, hunks: list[Any]) -> tuple[str, int, int]:
    lines = [f"--- a/{path}", f"+++ b/{path}"]
    added = removed = 0
    for hunk in hunks:
        if not isinstance(hunk, dict):
            continue
        lines.append(
            f"@@ -{hunk.get('oldStart', 0)},{hunk.get('oldLines', 0)} "
            f"+{hunk.get('newStart', 0)},{hunk.get('newLines', 0)} @@"
        )
        for line in hunk.get("lines") or []:
            text = str(line)
            lines.append(text)
            added += text.startswith("+")
            removed += text.startswith("-")
    return "\n".join(lines) + "\n", added, removed


def _relative(path: str) -> str:
    return path.removeprefix(_WORKSPACE_PREFIX)


def _join(*parts: Any) -> str:
    return "\n".join(part for part in parts if isinstance(part, str) and part)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(item.get("text") or "") for item in content if isinstance(item, dict))
    return ""


def _content(event: dict[str, Any]) -> list[dict[str, Any]]:
    message = event.get("message") if isinstance(event.get("message"), dict) else {}
    content = message.get("content")
    return (
        [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []
    )


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _epoch(value: Any) -> float | None:
    if isinstance(value, int | float):
        return float(value / 1000 if value > 10**11 else value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _decode(line: str) -> dict[str, Any] | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    return event if isinstance(event, dict) else None

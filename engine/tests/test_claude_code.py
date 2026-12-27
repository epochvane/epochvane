import json
import time
from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import ValidationError

from epochvane.orchestration.failures import classify
from epochvane.resources.models import AgentModelSpec, ModelProviderSpec
from epochvane.runtimes import (
    AgentRequest,
    AgentUsage,
    ClaudeCodeRuntime,
    FailureKind,
    RuntimeFailure,
)
from epochvane.runtimes.claude_code import Trace, unified_diff
from epochvane.sandboxes import ExecResult, Sandbox

SESSION = "a19a6046-175b-410a-8659-1d0f8bc31c0a"
SUBSCRIPTION = ModelProviderSpec(
    type="ClaudeSubscription",
    credentials={"secretRef": {"name": "claude-subscription", "key": "token"}},
)


def make_request(read_only: bool = False, **changes) -> AgentRequest:
    request = AgentRequest(
        role="reviewer" if read_only else "implementer",
        prompt="do it",
        read_only=read_only,
        model=AgentModelSpec(provider_ref="claude", model="opus"),
        provider=SUBSCRIPTION,
        endpoint="",
        token="sk-ant-oat01-secret",
        timeout=timedelta(minutes=1),
    )
    return replace(request, **changes)


def lines(*items: dict) -> str:
    return "\n".join(json.dumps({"session_id": SESSION, **item}) for item in items)


def tool_use(id: str, name: str, given: dict) -> dict:
    content = [{"type": "tool_use", "id": id, "name": name, "input": given}]
    return {"type": "assistant", "message": {"content": content}}


def tool_result(id: str, outcome: dict, content: str = "", error: bool = False) -> dict:
    block = {"type": "tool_result", "tool_use_id": id, "content": content, "is_error": error}
    return {"type": "user", "message": {"content": [block]}, "tool_use_result": outcome}


def said(text: str) -> dict:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def finished(text: str = "Done.", error: bool = False, subtype: str = "success") -> dict:
    return {"type": "result", "subtype": subtype, "is_error": error, "result": text}


INIT = {"type": "system", "subtype": "init", "model": "claude-opus", "tools": ["Read"]}
EDIT = tool_use(
    "t1", "Edit", {"file_path": "/workspace/calc.go", "old_string": "a", "new_string": "b"}
)
EDITED = tool_result(
    "t1",
    {
        "filePath": "/workspace/calc.go",
        "structuredPatch": [
            {
                "oldStart": 1,
                "oldLines": 3,
                "newStart": 1,
                "newLines": 5,
                "lines": [" package calc", " ", " func Add()", "+", "+func Sub()"],
            }
        ],
    },
    "The file has been updated successfully.",
)
BASH = tool_use("t2", "Bash", {"command": "go test ./...", "description": "Run the tests"})
TESTED = tool_result("t2", {"stdout": "ok  calc", "stderr": "", "interrupted": False}, "ok  calc")


def shell_of(exit_code: int, stdout: str, stderr: str = "", calls: list | None = None):
    async def shell(argv, env, timeout, on_line):
        if calls is not None:
            calls.append((argv, env))
        for line in stdout.splitlines():
            await on_line(line)
        return ExecResult(exit_code=exit_code, stdout=stdout, stderr=stderr)

    return shell


async def run(stream: str, exit_code: int = 0, request=None, stderr: str = "", calls=None):
    sandbox = Sandbox(name="s", template="t", workspace="/workspace", state="/state")
    shell = shell_of(exit_code, stream, stderr, calls)
    return await ClaudeCodeRuntime(https_proxy="http://gw:8789").run(
        request or make_request(), sandbox, shell
    )


async def failure_of(stream: str, exit_code: int = 1, stderr: str = "") -> RuntimeFailure:
    with pytest.raises(RuntimeFailure) as raised:
        await run(stream, exit_code, stderr=stderr)
    return raised.value


async def test_runs_claude_headless_with_the_subscription_token():
    calls, seen, sessions = [], [], []

    async def observe(activity):
        seen.append((activity.kind, activity.message))

    request = make_request(on_activity=observe, on_session=sessions.append)
    stream = lines(INIT, EDIT, EDITED, BASH, TESTED, said("All done."), finished("All done."))
    reply = await run(stream, request=request, calls=calls)

    argv, env = calls[0]
    assert reply.text == "All done."
    assert reply.session_id == SESSION
    assert sessions == [SESSION]
    assert argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert argv[argv.index("--tools") + 1] == "Read,Edit,Write,Glob,Grep"
    assert argv[argv.index("--disallowedTools") + 1] == "Read(//proc/**)"
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--setting-sources") + 1] == "user"
    assert "--resume" not in argv
    assert argv[-1] == "do it"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-secret"
    assert env["ANTHROPIC_API_KEY"] == ""
    assert env["CLAUDE_CONFIG_DIR"] == "/state"
    assert env["HTTPS_PROXY"] == "http://gw:8789"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert seen == [("tool", "edit calc.go"), ("tool", "bash Run the tests"), ("text", "All done.")]
    assert "sk-ant" not in repr(request)


async def test_add_dir_grants_access_to_the_attachments_directory():
    calls = []
    sandbox = Sandbox(
        name="s", template="t", workspace="/workspace", state="/state", attachments="/attachments"
    )
    shell = shell_of(0, lines(finished()), calls=calls)
    reply = await ClaudeCodeRuntime().run(make_request(), sandbox, shell)
    argv, _ = calls[0]
    assert reply.text == "Done."
    assert argv[argv.index("--add-dir") + 1] == "/attachments"
    assert argv[argv.index("--add-dir") + 2] == "--setting-sources"
    assert argv[-1] == "do it"

    calls = []
    sandbox = Sandbox(name="s", template="t", workspace="/workspace", state="/state")
    shell = shell_of(0, lines(finished()), calls=calls)
    await ClaudeCodeRuntime().run(make_request(), sandbox, shell)
    argv, _ = calls[0]
    assert "--add-dir" not in argv
    assert argv[-1] == "do it"


async def test_usage_comes_from_the_result_event():
    stream = lines(
        INIT,
        {
            **finished("All done."),
            "usage": {
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_read_input_tokens": 3,
                "cache_creation_input_tokens": 1,
            },
        },
    )
    reply = await run(stream)
    assert reply.usage == AgentUsage(input=10, output=5, cache_read=3, cache_write=1)


async def test_read_only_roles_get_no_edits_or_shell_and_resume_their_session():
    calls = []
    request = make_request(read_only=True, session_id=SESSION)
    await run(lines(INIT, finished('{"approved": true}')), request=request, calls=calls)
    argv, _ = calls[0]
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep"
    assert argv[argv.index("--allowedTools") + 1] == "Read,Glob,Grep"
    assert argv[argv.index("--resume") + 1] == SESSION


def test_an_edit_carries_its_diff_and_counts():
    [activity] = trace_with(EDIT).record(json.dumps(EDITED))
    assert activity.message == "edit calc.go"
    assert activity.data["path"] == "calc.go"
    assert activity.data["added"] == 2
    assert activity.data["removed"] == 0
    assert activity.data["diff"].startswith("--- a/calc.go\n+++ b/calc.go\n@@ -1,3 +1,5 @@\n")
    assert activity.data["status"] == "completed"


def trace_with(*calls: dict) -> Trace:
    trace = Trace()
    for call in calls:
        trace.record(json.dumps(call))
    return trace


def test_a_shell_call_carries_command_output_and_exit_code():
    trace = trace_with(BASH)
    [ok] = trace.record(json.dumps(TESTED))
    assert ok.data["command"] == "go test ./..."
    assert ok.data["output"] == "ok  calc"
    assert ok.data["exitCode"] == 0

    trace = trace_with(BASH)
    failed = tool_result("t2", {"stdout": "", "stderr": "FAIL"}, "Exit code 2\nFAIL", error=True)
    [bad] = trace.record(json.dumps(failed))
    assert bad.data["exitCode"] == 2
    assert bad.data["status"] == "error"
    assert bad.data["output"] == "FAIL"


def test_a_new_file_shows_its_content():
    write = tool_use("t3", "Write", {"file_path": "/workspace/new.go", "content": "package x\n"})
    created = tool_result("t3", {"type": "create", "filePath": "/workspace/new.go", "content": "x"})
    [activity] = trace_with(write).record(json.dumps(created))
    assert activity.message == "write new.go"
    assert activity.data["content"] == "package x\n"


def test_unified_diff_counts_lines():
    hunk = {"oldStart": 2, "oldLines": 1, "newStart": 2, "newLines": 1, "lines": ["-a", "+b"]}
    diff, added, removed = unified_diff("f.go", [hunk])
    assert diff == "--- a/f.go\n+++ b/f.go\n@@ -2,1 +2,1 @@\n-a\n+b\n"
    assert (added, removed) == (1, 1)


async def test_an_error_result_is_a_model_error_that_keeps_the_session():
    failure = await failure_of(lines(INIT, finished("API Error: 500 boom", error=True)))
    assert failure.kind is FailureKind.MODEL_ERROR
    assert failure.retryable
    assert failure.session_id == SESSION
    assert "500 boom" in str(failure)


async def test_a_usage_limit_waits_for_its_reset():
    resets = int(time.time()) + 3600
    stream = lines(
        INIT,
        {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": resets}},
        finished("Claude usage limit reached", error=True),
    )
    failure = await failure_of(stream)
    assert failure.retryable
    assert timedelta(minutes=59) < failure.retry_after <= timedelta(minutes=61)
    assert classify(failure).application_error().next_retry_delay == failure.retry_after


async def test_a_lost_sign_in_stops_the_run():
    stream = lines(INIT, finished("Invalid API key · Please run /login", error=True))
    failure = await failure_of(stream)
    assert not failure.retryable
    assert "setup-token" in str(failure)


async def test_a_crash_without_a_result_is_retried():
    failure = await failure_of(lines(INIT), exit_code=137, stderr="Killed")
    assert failure.kind is FailureKind.RUNTIME_CRASH
    assert failure.retryable


async def test_a_reply_falls_back_to_the_last_text_without_a_result():
    reply = await run(lines(INIT, said("partial"), BASH, TESTED, said("final")))
    assert reply.text == "final"


async def test_needs_a_subscription_provider_and_its_token():
    other = ModelProviderSpec(type="OpenAICompatible", endpoint="http://llm/v1")
    for request in (make_request(provider=other), make_request(token=None)):
        with pytest.raises(RuntimeFailure) as raised:
            await run(lines(finished()), request=request)
        assert not raised.value.retryable


def test_subscription_providers_need_a_token_and_others_an_endpoint():
    with pytest.raises(ValidationError):
        ModelProviderSpec(type="ClaudeSubscription")
    with pytest.raises(ValidationError):
        ModelProviderSpec(type="OpenAICompatible")
    assert SUBSCRIPTION.subscription
    assert SUBSCRIPTION.endpoint == ""


class Untouchable:
    def lease(self, *args):
        raise AssertionError("a subscription never goes through the model proxy")


async def test_the_worker_hands_over_the_subscription_token_without_the_proxy(tmp_path):
    from types import SimpleNamespace

    from temporalio.exceptions import ApplicationError

    from epochvane.config.secrets import EnvSecretResolver
    from epochvane.orchestration.activities import RunActivities

    def activities(environ: dict) -> RunActivities:
        return RunActivities(
            runtimes={},
            sandboxes=None,
            workspaces=tmp_path,
            events=None,
            gateway=Untouchable(),
            secrets=EnvSecretResolver(environ),
        )

    role = SimpleNamespace(provider=SUBSCRIPTION, provider_name="claude")
    given = activities({"CLAUDE_SUBSCRIPTION_TOKEN": "sk-ant-oat01-x"})
    async with given._model_access(None, role) as (endpoint, token, traffic):
        assert (endpoint, token, traffic) == ("", "sk-ant-oat01-x", None)

    with pytest.raises(ApplicationError) as raised:
        async with activities({})._model_access(None, role):
            pass
    assert raised.value.non_retryable

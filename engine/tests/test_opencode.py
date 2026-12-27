import asyncio
import json
import time
from dataclasses import replace
from datetime import timedelta

import pytest

from epochvane.resources.models import AgentModelSpec, ModelProviderSpec
from epochvane.runtimes import (
    AgentRequest,
    AgentUsage,
    FailureKind,
    Liveness,
    OpenCodeRuntime,
    RuntimeFailure,
    watched,
)
from epochvane.runtimes.opencode import DIFF_LIMIT, activity_of, opencode_config, parse_events
from epochvane.sandboxes import ExecResult, Sandbox


def make_request(read_only: bool = False) -> AgentRequest:
    return AgentRequest(
        role="implementer",
        prompt="do it",
        read_only=read_only,
        model=AgentModelSpec(provider_ref="p", model="coder", context_window=1000),
        provider=ModelProviderSpec(
            type="OpenAICompatible",
            endpoint="http://llm/v1",
            credentials={"secretRef": {"name": "model-credentials", "key": "api-key"}},
        ),
        endpoint="http://proxy:8788/v1",
        token="epv_run_token",
        timeout=timedelta(minutes=1),
    )


def events(*items: dict) -> str:
    return "\n".join(json.dumps({"sessionID": "ses_1", **item}) for item in items)


def test_reply_is_text_of_final_step():
    reply = parse_events(
        events(
            {"type": "step_start"},
            {"type": "text", "part": {"text": "thinking"}},
            {"type": "tool_use"},
            {"type": "step_start"},
            {"type": "text", "part": {"text": "done "}},
            {"type": "text", "part": {"text": "now"}},
            {"type": "step_finish"},
        )
    )
    assert reply.text == "done now"
    assert reply.session_id == "ses_1"


def test_usage_is_summed_over_step_finish_events():
    reply = parse_events(
        events(
            {"type": "step_start"},
            {"type": "text", "part": {"text": "first"}},
            {
                "type": "step_finish",
                "part": {
                    "tokens": {
                        "input": 10,
                        "output": 5,
                        "reasoning": 2,
                        "cache": {"read": 3, "write": 1},
                    }
                },
            },
            {"type": "step_start"},
            {"type": "text", "part": {"text": "done"}},
            {
                "type": "step_finish",
                "part": {
                    "tokens": {"input": 1, "output": "bad", "reasoning": 3, "cache": {"read": 4}}
                },
            },
        )
    )
    assert reply.text == "done"
    assert reply.usage == AgentUsage(input=11, output=10, cache_read=7, cache_write=1)


def test_usage_is_none_without_tokens():
    reply = parse_events(events({"type": "step_start"}, {"type": "text", "part": {"text": "done"}}))
    assert reply.usage is None


@pytest.mark.parametrize(
    "stream", [events({"type": "error", "error": {"m": "x"}}), events({"type": "step_start"})]
)
def test_errors_and_empty_replies_raise(stream):
    with pytest.raises(RuntimeFailure):
        parse_events(stream)


def test_config_maps_provider_model_and_permissions():
    config = opencode_config(make_request(read_only=True))
    provider = config["provider"]["epochvane"]
    assert provider["options"] == {"baseURL": "http://proxy:8788/v1", "apiKey": "epv_run_token"}
    assert provider["models"]["coder"]["limit"]["context"] == 1000
    assert config["permission"]["edit"] == "deny"


async def test_run_invokes_opencode_through_shell():
    calls = []

    seen = []
    stream = events(
        {"type": "tool_use", "part": {"tool": "write", "state": {"title": "a.js"}}},
        {"type": "text", "part": {"text": "ok"}},
    )

    async def shell(argv, env, timeout, on_line):
        calls.append((argv, env))
        for line in stream.splitlines():
            await on_line(line)
        return ExecResult(exit_code=0, stdout=stream, stderr="")

    async def observe(activity):
        seen.append((activity.kind, activity.message))

    request = replace(make_request(), on_activity=observe)
    sandbox = Sandbox(name="s", template="t", workspace="/ws")
    reply = await OpenCodeRuntime().run(request, sandbox, shell)

    argv, env = calls[0]
    assert reply.text == "ok"
    assert argv[argv.index("--model") + 1] == "epochvane/coder"
    assert argv[argv.index("--agent") + 1] == "build"
    assert argv[argv.index("--dir") + 1] == "/ws"
    assert json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]["epochvane"]
    assert env["XDG_CONFIG_HOME"] == "/tmp/epochvane-opencode"
    assert seen == [("tool", "write a.js"), ("text", "ok")]


def test_config_never_carries_the_real_endpoint_or_credentials():
    request = make_request()
    text = json.dumps(opencode_config(request))
    assert "http://llm" not in text
    assert "model-credentials" not in text
    assert "epv_run_token" not in repr(request)


def shell_returning(exit_code: int, stdout: str = "", stderr: str = "", calls: list | None = None):
    async def shell(argv, env, timeout, on_line):
        if calls is not None:
            calls.append((argv, env))
        for line in stdout.splitlines():
            await on_line(line)
        return ExecResult(exit_code=exit_code, stdout=stdout, stderr=stderr)

    return shell


async def failure_of(shell, request=None) -> RuntimeFailure:
    sandbox = Sandbox(name="s", template="t", workspace="/ws")
    with pytest.raises(RuntimeFailure) as raised:
        await OpenCodeRuntime().run(request or make_request(), sandbox, shell)
    return raised.value


async def test_the_step_timeout_is_classified_with_a_diagnostic():
    stdout = events({"type": "step_start"}, {"type": "tool_use", "part": {"tool": "read"}})
    failure = await failure_of(shell_returning(124, stdout, "partial log\ntimed out"))
    assert failure.kind is FailureKind.TIMEOUT
    assert failure.retryable
    assert failure.session_id == "ses_1"
    assert "exit code: 124" in failure.diagnostic
    assert "last events: step_start, tool_use" in failure.diagnostic
    assert "partial log" in failure.diagnostic


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        ({"name": "APIError", "data": {"message": "overloaded", "statusCode": 503}}, True),
        ({"name": "APIError", "data": {"message": "slow down", "statusCode": 429}}, True),
        ({"name": "APIError", "data": {"message": "forbidden", "statusCode": 403}}, False),
        ({"name": "APIError", "data": {"message": "no such model", "statusCode": 404}}, False),
        ({"name": "APIError", "data": {"message": "x", "isRetryable": False}}, False),
        ({"name": "ProviderInitError"}, True),
    ],
)
async def test_model_errors_are_retryable_only_when_transient(error, retryable):
    failure = await failure_of(shell_returning(1, events({"type": "error", "error": error})))
    assert failure.kind is FailureKind.MODEL_ERROR
    assert failure.retryable is retryable
    assert "error event:" in failure.diagnostic


async def test_a_crash_without_error_events_is_a_retryable_runtime_crash():
    failure = await failure_of(shell_returning(137, "not json\n", "Segmentation fault"))
    assert failure.kind is FailureKind.RUNTIME_CRASH
    assert failure.retryable
    assert "Segmentation fault" in failure.diagnostic


async def test_a_truncated_turn_is_an_empty_reply():
    stdout = events(
        {"type": "step_start"},
        {"type": "reasoning", "part": {"text": "hmm"}},
        {"type": "step_finish", "part": {"reason": "length"}},
    )
    failure = await failure_of(shell_returning(0, stdout))
    assert failure.kind is FailureKind.EMPTY_REPLY
    assert "output token limit" in str(failure)
    assert "finish reason: length" in failure.diagnostic


async def test_a_retry_continues_the_session_with_persisted_state():
    calls, sessions, seen = [], [], []

    async def observe(activity):
        seen.append(activity.kind)

    request = replace(
        make_request(), session_id="ses_0", on_session=sessions.append, on_activity=observe
    )
    stdout = events({"type": "reasoning"}, {"type": "text", "part": {"text": "ok"}})
    sandbox = Sandbox(name="s", template="t", workspace="/ws", state="/state")
    reply = await OpenCodeRuntime().run(request, sandbox, shell_returning(0, stdout, calls=calls))

    argv, env = calls[0]
    assert argv[argv.index("--session") + 1] == "ses_0"
    assert argv[-1] == "do it"
    assert env["XDG_DATA_HOME"] == "/state"
    assert sessions == ["ses_1"]
    assert seen == ["thinking", "text"]
    assert reply.session_id == "ses_1"


def test_vision_model_enables_image_input():
    request = make_request()
    request = replace(request, model=request.model.model_copy(update={"vision": True}))
    model = opencode_config(request)["provider"]["epochvane"]["models"]["coder"]
    assert model["attachment"] is True
    assert model["modalities"] == {"input": ["text", "image"], "output": ["text"]}


def test_attachments_directory_is_allowed_outside_the_workspace():
    config = opencode_config(make_request(), "/attachments")
    assert config["permission"]["external_directory"] == {"/attachments/*": "allow"}
    assert config["permission"]["edit"] == "allow"
    assert config["permission"]["bash"] == "allow"
    assert config["permission"]["webfetch"] == "deny"


def test_no_vision_or_attachments_keys_by_default():
    config = opencode_config(make_request())
    model = config["provider"]["epochvane"]["models"]["coder"]
    assert "attachment" not in model
    assert "modalities" not in model
    assert "external_directory" not in config["permission"]


def test_output_limit_comes_from_the_model():
    request = make_request()
    model = request.model.model_copy(update={"max_output_tokens": 32000})
    config = opencode_config(replace(request, model=model))
    assert config["provider"]["epochvane"]["models"]["coder"]["limit"]["output"] == 32000
    assert opencode_config(request)["provider"]["epochvane"]["models"]["coder"]["limit"] == {
        "context": 1000,
        "output": 8192,
    }


async def test_watched_kills_a_stalled_call_but_not_a_slow_live_one():
    liveness = Liveness()
    liveness.session = "ses_9"

    async def alive():
        for _ in range(6):
            await asyncio.sleep(0.05)
            liveness.saw_output()
        return "done"

    assert await watched(alive(), liveness, timedelta(milliseconds=150)) == "done"

    with pytest.raises(RuntimeFailure) as raised:
        await watched(asyncio.Event().wait(), Liveness(), timedelta(milliseconds=100))
    assert raised.value.kind is FailureKind.TIMEOUT
    assert "stalled" in str(raised.value)


async def test_model_traffic_counts_as_liveness():
    class Traffic:
        last = None
        in_flight = 1

    traffic = Traffic()
    liveness = Liveness(traffic)

    async def streaming():
        for _ in range(6):
            await asyncio.sleep(0.05)
            traffic.last = time.monotonic()
        return "done"

    assert await watched(streaming(), liveness, timedelta(milliseconds=150)) == "done"
    assert "1 in flight" in liveness.describe()


async def test_a_prompt_too_long_for_one_argument_fails_without_running():
    ran = []

    async def shell(argv, env, timeout, on_line=None):
        ran.append(argv)
        return ExecResult(exit_code=0, stdout="", stderr="")

    request = replace(make_request(), prompt="x" * 130_000)
    failure = await failure_of(shell, request)
    assert not ran
    assert failure.kind is FailureKind.RUNTIME_CRASH
    assert not failure.retryable
    assert "130000 bytes" in str(failure)


# Shapes captured from `opencode run --format json` (edit and bash tool calls).
EDIT_DIFF = (
    "Index: /workspace/calc.go\n===\n--- /workspace/calc.go\n+++ /workspace/calc.go\n"
    "@@ -1,3 +1,5 @@\n package calc\n \n func Add(a, b int) int { return a + b }\n+\n"
    "+func Sub(a, b int) int { return a - b }\n"
)
EDIT_EVENT = {
    "type": "tool_use",
    "part": {
        "type": "tool",
        "tool": "edit",
        "state": {
            "status": "completed",
            "input": {"filePath": "/workspace/calc.go", "oldString": "a", "newString": "b"},
            "output": "Edit applied successfully.",
            "metadata": {
                "diff": EDIT_DIFF,
                "filediff": {"file": "/workspace/calc.go", "additions": 2, "deletions": 0},
            },
            "title": "calc.go",
        },
    },
}
BASH_EVENT = {
    "type": "tool_use",
    "part": {
        "type": "tool",
        "tool": "bash",
        "state": {
            "status": "completed",
            "input": {"command": "go test ./..."},
            "output": "ok  example.com/calc\n",
            "metadata": {"output": "ok  example.com/calc\n", "exit": 0},
            "title": "go test ./...",
        },
    },
}


def test_an_edit_carries_its_diff_and_line_counts():
    activity = activity_of(EDIT_EVENT)
    assert activity is not None
    assert activity.message == "edit calc.go"
    assert activity.data["path"] == "calc.go"
    assert activity.data["added"] == 2 and activity.data["removed"] == 0
    assert "+func Sub(a, b int) int" in activity.data["diff"]
    assert "/workspace/" not in activity.data["diff"]


def test_a_shell_call_carries_command_exit_code_and_output():
    activity = activity_of(BASH_EVENT)
    assert activity is not None
    assert activity.data["command"] == "go test ./..."
    assert activity.data["exitCode"] == 0
    assert activity.data["output"].startswith("ok  example.com/calc")


def test_large_tool_detail_is_cut():
    event = json.loads(json.dumps(EDIT_EVENT))
    event["part"]["state"]["metadata"]["diff"] = "+x\n" * DIFF_LIMIT
    activity = activity_of(event)
    assert activity is not None
    assert len(activity.data["diff"]) < DIFF_LIMIT + 100
    assert "cut" in activity.data["diff"]

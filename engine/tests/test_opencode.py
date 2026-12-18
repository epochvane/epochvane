import json
from dataclasses import replace
from datetime import timedelta

import pytest

from epochvane.resources.models import AgentModelSpec, ModelProviderSpec
from epochvane.runtimes import AgentRequest, OpenCodeRuntime, RuntimeFailure
from epochvane.runtimes.opencode import opencode_config, parse_events
from epochvane.sandboxes import ExecResult, Sandbox


def make_request(read_only: bool = False) -> AgentRequest:
    return AgentRequest(
        role="implementer",
        prompt="do it",
        read_only=read_only,
        model=AgentModelSpec(provider_ref="p", model="coder", context_window=1000),
        provider=ModelProviderSpec(type="OpenAICompatible", endpoint="http://llm/v1"),
        api_key="secret",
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


@pytest.mark.parametrize(
    "stream", [events({"type": "error", "error": {"m": "x"}}), events({"type": "step_start"})]
)
def test_errors_and_empty_replies_raise(stream):
    with pytest.raises(RuntimeFailure):
        parse_events(stream)


def test_config_maps_provider_model_and_permissions():
    config = opencode_config(make_request(read_only=True))
    provider = config["provider"]["epochvane"]
    assert provider["options"] == {"baseURL": "http://llm/v1", "apiKey": "secret"}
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

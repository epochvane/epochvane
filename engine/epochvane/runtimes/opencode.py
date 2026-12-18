import json

from epochvane.sandboxes import Sandbox

from .contract import AgentActivity, AgentReply, AgentRequest, RuntimeFailure, Shell

PROVIDER_ID = "epochvane"
CONFIG_HOME = "/tmp/epochvane-opencode"

_PACKAGES = {
    "OpenAICompatible": "@ai-sdk/openai-compatible",
    "OpenAI": "@ai-sdk/openai",
    "Anthropic": "@ai-sdk/anthropic",
}


class OpenCodeRuntime:
    def __init__(self, binary: str = "opencode") -> None:
        self._binary = binary

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        env = {
            "OPENCODE_CONFIG_CONTENT": json.dumps(opencode_config(request)),
            "XDG_CONFIG_HOME": CONFIG_HOME,
        }
        argv = [
            self._binary,
            "run",
            "--pure",
            "--format",
            "json",
            "--dir",
            sandbox.workspace,
            "--model",
            f"{PROVIDER_ID}/{request.model.model}",
            "--agent",
            "plan" if request.read_only else "build",
            request.prompt,
        ]

        async def observe(line: str) -> None:
            if activity := activity_from(line):
                await request.on_activity(activity)

        result = await shell(argv, env, request.timeout, observe)
        if not result.ok:
            raise RuntimeFailure(f"opencode exited {result.exit_code}: {result.stderr[-2000:]}")
        return parse_events(result.stdout)


def opencode_config(request: AgentRequest) -> dict:
    provider, model = request.provider, request.model
    options = {"baseURL": provider.endpoint}
    if request.api_key:
        options["apiKey"] = request.api_key
    model_options: dict = {"tools": model.capabilities.tool_calling}
    if model.context_window:
        model_options["limit"] = {"context": model.context_window, "output": 8192}
    mutation = "deny" if request.read_only else "allow"
    return {
        "provider": {
            PROVIDER_ID: {
                "npm": _PACKAGES[provider.type],
                "options": options,
                "models": {model.model: model_options},
            }
        },
        "permission": {"edit": mutation, "bash": mutation, "webfetch": "deny"},
    }


def activity_from(line: str) -> AgentActivity | None:
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        return None
    part = event.get("part") or {}
    match event.get("type"):
        case "text":
            return AgentActivity("text", part.get("text", ""))
        case "tool_use":
            state = part.get("state") or {}
            return AgentActivity("tool", f"{part.get('tool')} {state.get('title') or ''}".strip())
    return None


def parse_events(stream: str) -> AgentReply:
    texts: list[str] = []
    session = None
    for line in filter(None, map(str.strip, stream.splitlines())):
        event = json.loads(line)
        session = event.get("sessionID", session)
        match event.get("type"):
            case "step_start":
                texts = []
            case "text":
                texts.append(event["part"]["text"])
            case "error":
                raise RuntimeFailure(f"opencode error: {json.dumps(event.get('error'))[:2000]}")
    if not texts:
        raise RuntimeFailure("opencode produced no reply")
    return AgentReply(text="".join(texts), session_id=session)

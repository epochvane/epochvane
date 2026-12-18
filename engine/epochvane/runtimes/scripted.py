import json

from epochvane.sandboxes import Sandbox

from .contract import AgentActivity, AgentReply, AgentRequest, RuntimeFailure, Shell


class ScriptedRuntime:
    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        match request.role:
            case "planner":
                return _json(
                    summary="Scripted plan",
                    tasks=[{"title": "Write report", "instructions": request.prompt[:200]}],
                )
            case "reviewer":
                return _json(approved=True, summary="Scripted approval", issues=[])
            case _:
                await request.on_activity(AgentActivity("tool", "write EPOCHVANE.md"))
                script = 'printf "# Scripted change\\n\\n%s\\n" "$1" > EPOCHVANE.md'
                result = await shell(["sh", "-c", script, "sh", request.prompt])
                if not result.ok:
                    raise RuntimeFailure(result.stderr)
                return AgentReply(text="wrote EPOCHVANE.md")


def _json(**payload: object) -> AgentReply:
    return AgentReply(text=json.dumps(payload))

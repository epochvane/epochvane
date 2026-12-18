from typing import Literal

from .base import Model, RefField, Resource


class Execution(Model):
    sandbox_template_ref: RefField


class RuntimeCapabilities(Model):
    streaming: bool = False
    permissions: bool = False
    session_restore: bool = False


class ModelSelection(Model):
    supported: bool = True


class RuntimeTools(Model):
    transport: Literal["mcp", "native"] = "mcp"


class AgentRuntimeSpec(Model):
    adapter: str
    execution: Execution
    capabilities: RuntimeCapabilities = RuntimeCapabilities()
    model_selection: ModelSelection = ModelSelection()
    tools: RuntimeTools = RuntimeTools()


class AgentRuntime(Resource):
    kind: Literal["AgentRuntime"] = "AgentRuntime"
    spec: AgentRuntimeSpec

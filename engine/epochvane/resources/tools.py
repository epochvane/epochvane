from typing import Any, Literal

from .base import Duration, Model, RefField, Resource, SecretRef

Decision = Literal["Allow", "Deny", "RequireApproval"]


class Transport(Model):
    type: Literal["StreamableHTTP", "SSE", "Stdio"]
    endpoint: str


class Authentication(Model):
    secret_ref: SecretRef


class Discovery(Model):
    enabled: bool = True
    require_tool_approval: bool = True


class ToolDefaults(Model):
    timeout: Duration | None = None
    max_response_size: str | None = None
    audit: bool = True


class ToolProviderSpec(Model):
    type: Literal["MCP", "Native"]
    transport: Transport
    authentication: Authentication | None = None
    classification: str | None = None
    discovery: Discovery = Discovery()
    defaults: ToolDefaults = ToolDefaults()


class ToolProvider(Resource):
    kind: Literal["ToolProvider"] = "ToolProvider"
    spec: ToolProviderSpec


class Subjects(Model):
    roles: list[str] = []
    projects: list[str] = []


class ToolRule(Model):
    name: str | None = None
    tools: list[str]
    decision: Decision
    constraints: dict[str, Any] = {}


class ToolAccessPolicySpec(Model):
    provider_ref: RefField
    default_decision: Decision = "Deny"
    subjects: Subjects = Subjects()
    rules: list[ToolRule] = []


class ToolAccessPolicy(Resource):
    kind: Literal["ToolAccessPolicy"] = "ToolAccessPolicy"
    spec: ToolAccessPolicySpec


class CapabilityLeaseSpec(Model):
    run_ref: str
    task_ref: str
    provider_ref: str
    tools: list[str]
    expires_after: Duration


class CapabilityLease(Resource):
    kind: Literal["CapabilityLease"] = "CapabilityLease"
    spec: CapabilityLeaseSpec

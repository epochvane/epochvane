from typing import Literal

from .base import Model, RefField, Resource, SecretRef


class Credentials(Model):
    secret_ref: SecretRef


class ProviderLimits(Model):
    max_concurrent_requests: int | None = None


class ModelProviderSpec(Model):
    type: Literal["OpenAICompatible", "Anthropic", "OpenAI"]
    endpoint: str
    credentials: Credentials | None = None
    data_classification: Literal["private", "internal", "public"] = "private"
    limits: ProviderLimits = ProviderLimits()


class ModelProvider(Resource):
    kind: Literal["ModelProvider"] = "ModelProvider"
    spec: ModelProviderSpec


class ModelCapabilities(Model):
    tool_calling: bool = False
    structured_output: bool = False
    streaming: bool = False


class AgentModelSpec(Model):
    provider_ref: RefField
    model: str
    capabilities: ModelCapabilities = ModelCapabilities()
    context_window: int | None = None
    max_output_tokens: int | None = None
    resource_pool_ref: RefField | None = None


class AgentModel(Resource):
    kind: Literal["AgentModel"] = "AgentModel"
    spec: AgentModelSpec

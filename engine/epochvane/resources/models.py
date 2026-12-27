from typing import Literal, Self

from pydantic import model_validator

from .base import Model, RefField, Resource, SecretRef


class Credentials(Model):
    secret_ref: SecretRef


class ProviderLimits(Model):
    max_concurrent_requests: int | None = None


class ModelProviderSpec(Model):
    type: Literal["OpenAICompatible", "Anthropic", "OpenAI", "ClaudeSubscription"]
    endpoint: str = ""
    """Where the model API is. A ClaudeSubscription has none: Claude Code signs in itself."""
    credentials: Credentials | None = None
    data_classification: Literal["private", "internal", "public"] = "private"
    limits: ProviderLimits = ProviderLimits()

    @property
    def subscription(self) -> bool:
        """Claude Code signs in with this provider's token itself, without the model proxy."""
        return self.type == "ClaudeSubscription"

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.subscription and not self.credentials:
            raise ValueError("a ClaudeSubscription provider needs credentials: its token")
        if not self.subscription and not self.endpoint:
            raise ValueError(f"a {self.type} provider needs an endpoint")
        return self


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
    vision: bool = False
    context_window: int | None = None
    max_output_tokens: int | None = None
    resource_pool_ref: RefField | None = None


class AgentModel(Resource):
    kind: Literal["AgentModel"] = "AgentModel"
    spec: AgentModelSpec

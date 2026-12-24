from typing import Annotated

from pydantic import Field, TypeAdapter

from .base import API_VERSION, ObjectMeta, Ref, Resource
from .models import AgentModel, ModelProvider
from .profile import AgentProfile
from .project import AgentProject
from .run import UID_PATTERN, AgentRun, BranchName, RunUid
from .runtime import AgentRuntime
from .tools import CapabilityLease, ToolAccessPolicy, ToolProvider

AnyResource = Annotated[
    ModelProvider
    | AgentModel
    | AgentRuntime
    | AgentProfile
    | AgentProject
    | AgentRun
    | ToolProvider
    | ToolAccessPolicy
    | CapabilityLease,
    Field(discriminator="kind"),
]

_adapter: TypeAdapter[AnyResource] = TypeAdapter(AnyResource)


def parse_resource(document: dict) -> Resource:
    return _adapter.validate_python(document)


__all__ = [
    "API_VERSION",
    "UID_PATTERN",
    "AgentModel",
    "AgentProfile",
    "AgentProject",
    "AgentRun",
    "AgentRuntime",
    "AnyResource",
    "BranchName",
    "CapabilityLease",
    "ModelProvider",
    "ObjectMeta",
    "Ref",
    "Resource",
    "RunUid",
    "ToolAccessPolicy",
    "ToolProvider",
    "parse_resource",
]

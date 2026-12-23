from typing import Annotated, Literal

from pydantic import Field

from .base import Model, RefField, Resource

UID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
RunUid = Annotated[str, Field(pattern=UID_PATTERN)]


class RunLimits(Model):
    max_parallel_agents: int = 1


class Publication(Model):
    mode: Literal["DraftMergeRequest", "MergeRequest", "None"] = "DraftMergeRequest"
    require_approval: bool = True


class AgentRunSpec(Model):
    project_ref: RefField
    profile_ref: RefField | None = None
    workflow_ref: RefField | None = None
    objective: str
    continues: RunUid | None = None
    skip_planning: bool = False
    client_message_id: str | None = None
    limits: RunLimits = RunLimits()
    publication: Publication = Publication()


class AgentRun(Resource):
    kind: Literal["AgentRun"] = "AgentRun"
    spec: AgentRunSpec

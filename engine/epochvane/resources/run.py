from typing import Literal

from .base import Model, RefField, Resource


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
    limits: RunLimits = RunLimits()
    publication: Publication = Publication()


class AgentRun(Resource):
    kind: Literal["AgentRun"] = "AgentRun"
    spec: AgentRunSpec

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, Field

from .base import Model, RefField, Resource

UID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
RunUid = Annotated[str, Field(pattern=UID_PATTERN)]

_INVALID_BRANCH = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]|\.\.|@\{|//|/\.|\.lock(?:/|$)")


def _branch_name(value: str) -> str:
    if (
        value in ("", "@", "HEAD")
        or value.startswith(("-", "/", ".", "refs/"))
        or value.endswith(("/", "."))
        or _INVALID_BRANCH.search(value)
    ):
        raise ValueError(f"{value!r} is not a valid branch name")
    return value


BranchName = Annotated[str, AfterValidator(_branch_name)]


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
    branch: BranchName | None = None
    skip_planning: bool = False
    update_from_base: bool = False
    client_message_id: str | None = None
    limits: RunLimits = RunLimits()
    publication: Publication = Publication()


class AgentRun(Resource):
    kind: Literal["AgentRun"] = "AgentRun"
    spec: AgentRunSpec

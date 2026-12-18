import hashlib

from epochvane.resources.base import Model
from epochvane.resources.models import AgentModelSpec, ModelProviderSpec
from epochvane.resources.profile import Approvals, ProfileLimits
from epochvane.resources.project import AgentProjectSpec
from epochvane.resources.run import AgentRunSpec
from epochvane.resources.runtime import AgentRuntimeSpec


class ResolvedRole(Model):
    runtime_name: str
    runtime: AgentRuntimeSpec
    model_name: str
    model: AgentModelSpec
    provider_name: str
    provider: ModelProviderSpec
    access_policies: tuple[str, ...]
    concurrency: int


class RunSnapshot(Model):
    run_name: str
    namespace: str
    uid: str
    run: AgentRunSpec
    project_name: str
    project: AgentProjectSpec
    profile_name: str
    approvals: Approvals
    limits: ProfileLimits
    roles: dict[str, ResolvedRole]

    @property
    def digest(self) -> str:
        payload = self.model_dump_json(by_alias=True)
        return hashlib.sha256(payload.encode()).hexdigest()

    @property
    def workflow_id(self) -> str:
        return f"epochvane/{self.namespace}/{self.uid}"

    @property
    def branch(self) -> str:
        return f"{self.project.publishing.branch_prefix}{self.run_name}-{self.uid[:8]}"

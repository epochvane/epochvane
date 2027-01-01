import hashlib
from datetime import timedelta

from epochvane.attachments import Attachment
from epochvane.resources.base import Model
from epochvane.resources.models import AgentModelSpec, ModelProviderSpec
from epochvane.resources.profile import Approvals, ProfileLimits
from epochvane.resources.project import AgentProjectSpec
from epochvane.resources.run import AgentRunSpec, RunUid
from epochvane.resources.runtime import AgentRuntimeSpec


class ResolvedModel(Model):
    model_name: str
    model: AgentModelSpec
    provider_name: str
    provider: ModelProviderSpec


class ResolvedRole(Model):
    runtime_name: str
    runtime: AgentRuntimeSpec
    model_name: str
    model: AgentModelSpec
    provider_name: str
    provider: ModelProviderSpec
    access_policies: tuple[str, ...]
    concurrency: int
    timeout: timedelta | None = None
    stall_timeout: timedelta | None = None
    alternates: tuple[ResolvedModel, ...] = ()
    fallback: str | None = None

    @property
    def permitted_models(self) -> tuple[str, ...]:
        return (self.model_name, *(alternate.model_name for alternate in self.alternates))

    def using(self, model_name: str) -> "ResolvedRole":
        if model_name == self.model_name:
            return self
        chosen = next(a for a in self.alternates if a.model_name == model_name)
        return self.model_copy(update=dict(chosen))

    def choosing(self, model_name: str) -> "ResolvedRole":
        """Make a permitted model the role's own for a whole run; the previous one stays
        permitted, so a failure gate still offers it."""
        if model_name == self.model_name:
            return self
        previous = ResolvedModel(
            model_name=self.model_name,
            model=self.model,
            provider_name=self.provider_name,
            provider=self.provider,
        )
        others = tuple(a for a in self.alternates if a.model_name != model_name)
        fallback = None if self.fallback == model_name else self.fallback
        return self.using(model_name).model_copy(
            update={"alternates": (previous, *others), "fallback": fallback}
        )


class ChangeSummary(Model):
    title: str
    latest: str
    summary: str = ""
    changes: tuple[str, ...] = ()
    request: str = ""


class Continuation(Model):
    parent_uid: RunUid
    branch: str
    base: str
    keeps_checkpoints: bool = False
    has_images: bool = False
    change: ChangeSummary | None = None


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
    continuation: Continuation | None = None
    attachments: tuple[Attachment, ...] = ()
    branch_slug: str = ""

    @property
    def digest(self) -> str:
        payload = self.model_dump_json(by_alias=True)
        return hashlib.sha256(payload.encode()).hexdigest()

    @property
    def workflow_id(self) -> str:
        return f"epochvane/{self.namespace}/{self.uid}"

    @property
    def branch(self) -> str:
        if self.run.branch is not None:
            return self.run.branch
        name = self.branch_slug or self.run_name
        return f"{self.project.publishing.branch_prefix}{name}-{self.uid[:8]}"

    @property
    def publishes_checkpoints(self) -> bool:
        if self.continuation is not None:
            return self.continuation.keeps_checkpoints
        return self.run.branch is not None

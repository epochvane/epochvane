from epochvane.config import ResourceNotFound, ResourceStore
from epochvane.resources import (
    AgentModel,
    AgentProfile,
    AgentProject,
    AgentRun,
    AgentRuntime,
    ModelProvider,
)
from epochvane.resources.profile import RoleBinding

from .snapshot import ResolvedRole, RunSnapshot

PLANNER = "planner"


class ResolutionError(ValueError):
    pass


class RunResolver:
    def __init__(self, store: ResourceStore) -> None:
        self._store = store

    def resolve(self, run: AgentRun) -> RunSnapshot:
        if not run.metadata.uid:
            raise ResolutionError(f"AgentRun {run.metadata.name} has no uid")
        namespace = run.metadata.namespace
        try:
            project = self._store.get(AgentProject, run.spec.project_ref.name, namespace)
            profile_ref = run.spec.profile_ref or project.spec.default_profile_ref
            profile = self._store.get(AgentProfile, profile_ref.name, namespace)
            if PLANNER not in profile.spec.roles:
                raise ResolutionError(f"AgentProfile {profile_ref.name} has no {PLANNER} role")
            roles = {
                role: self._resolve_role(binding, project, namespace)
                for role, binding in profile.spec.roles.items()
            }
        except ResourceNotFound as error:
            raise ResolutionError(f"AgentRun {run.metadata.name}: missing {error}") from error

        return RunSnapshot(
            run_name=run.metadata.name,
            namespace=namespace,
            uid=run.metadata.uid,
            run=run.spec,
            project_name=project.metadata.name,
            project=project.spec,
            profile_name=profile.metadata.name,
            approvals=profile.spec.approvals,
            limits=profile.spec.limits,
            roles=roles,
        )

    def _resolve_role(
        self, binding: RoleBinding, project: AgentProject, namespace: str
    ) -> ResolvedRole:
        runtime = self._store.get(AgentRuntime, binding.runtime_ref.name, namespace)
        model = self._store.get(AgentModel, binding.model_ref.name, namespace)
        provider = self._store.get(ModelProvider, model.spec.provider_ref.name, namespace)
        project_policies = {ref.name for ref in project.spec.tools.access_policy_refs}
        role_policy = binding.access_policy_ref
        policies = project_policies & {role_policy.name} if role_policy else set()
        return ResolvedRole(
            runtime_name=runtime.metadata.name,
            runtime=runtime.spec,
            model_name=model.metadata.name,
            model=model.spec,
            provider_name=provider.metadata.name,
            provider=provider.spec,
            access_policies=tuple(sorted(policies)),
            concurrency=binding.concurrency,
        )

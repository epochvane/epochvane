from collections.abc import Mapping

from epochvane.config import ResourceNotFound, ResourceStore
from epochvane.resources import (
    AgentModel,
    AgentProfile,
    AgentProject,
    AgentRun,
    AgentRuntime,
    ModelProvider,
)
from epochvane.resources.profile import AgentProfileSpec, RoleBinding
from epochvane.resources.run import AgentRunSpec

from .naming import branch_slug
from .snapshot import ResolvedModel, ResolvedRole, RunSnapshot

PLANNER = "planner"
IMPLEMENTER = "implementer"
REVIEWER = "reviewer"
TAKEOVER = "takeover"
"""Optional: finishes a task when the implementer's repair rounds run out."""


class ResolutionError(ValueError):
    pass


class RunResolver:
    def __init__(self, store: ResourceStore) -> None:
        self._store = store

    def resolve(self, run: AgentRun, models: Mapping[str, str] | None = None) -> RunSnapshot:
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
                role: self._resolve_role(binding, profile.spec, project, namespace)
                for role, binding in profile.spec.roles.items()
            }
        except ResourceNotFound as error:
            raise ResolutionError(f"AgentRun {run.metadata.name}: missing {error}") from error
        _check_branch(run.spec, project.spec.repository.default_branch)
        _check_update(run.spec)
        for role, model_name in (models or {}).items():
            if role not in roles:
                raise ResolutionError(f"AgentProfile {profile_ref.name} has no {role} role")
            if model_name not in roles[role].permitted_models:
                choices = ", ".join(roles[role].permitted_models)
                message = f"{model_name} is not permitted for {role}; choose: {choices}"
                raise ResolutionError(message)
            roles[role] = roles[role].choosing(model_name)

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
            branch_slug=branch_slug(run.spec.objective),
        )

    def _resolve_role(
        self,
        binding: RoleBinding,
        profile: AgentProfileSpec,
        project: AgentProject,
        namespace: str,
    ) -> ResolvedRole:
        runtime = self._store.get(AgentRuntime, binding.runtime_ref.name, namespace)
        primary = self._resolve_model(binding.model_ref.name, namespace)
        project_policies = {ref.name for ref in project.spec.tools.access_policy_refs}
        role_policy = binding.access_policy_ref
        policies = project_policies & {role_policy.name} if role_policy else set()
        return ResolvedRole(
            runtime_name=runtime.metadata.name,
            runtime=runtime.spec,
            **dict(primary),
            access_policies=tuple(sorted(policies)),
            concurrency=binding.concurrency,
            timeout=binding.timeout,
            stall_timeout=binding.stall_timeout,
            alternates=tuple(
                self._resolve_model(name, namespace) for name in _alternates(binding, profile)
            ),
            fallback=binding.fallback_model_ref.name if binding.fallback_model_ref else None,
        )

    def _resolve_model(self, name: str, namespace: str) -> ResolvedModel:
        model = self._store.get(AgentModel, name, namespace)
        provider = self._store.get(ModelProvider, model.spec.provider_ref.name, namespace)
        return ResolvedModel(
            model_name=model.metadata.name,
            model=model.spec,
            provider_name=provider.metadata.name,
            provider=provider.spec,
        )


def _check_branch(spec: AgentRunSpec, default_branch: str) -> None:
    if spec.branch is None:
        return
    if spec.continues is not None:
        raise ResolutionError("a continuing run publishes to its parent's branch; leave out branch")
    if spec.branch == default_branch:
        raise ResolutionError(
            f"{spec.branch} is the project's default branch; a run never publishes to it"
        )


def _check_update(spec: AgentRunSpec) -> None:
    if spec.update_from_base and spec.continues is None:
        raise ResolutionError(
            "updateFromBase needs continues: only the branch of an earlier run can be updated"
        )


def permitted_models(binding: RoleBinding, profile: AgentProfileSpec) -> list[str]:
    """The role's model first, then every model it may be switched to."""
    return [binding.model_ref.name, *_alternates(binding, profile)]


def _alternates(binding: RoleBinding, profile: AgentProfileSpec) -> list[str]:
    named = [
        *(ref.name for ref in binding.alternate_model_refs),
        *([binding.fallback_model_ref.name] if binding.fallback_model_ref else []),
        *(other.model_ref.name for other in profile.roles.values()),
    ]
    return [name for name in dict.fromkeys(named) if name != binding.model_ref.name]

from typing import Literal

from .base import Duration, Model, RefField, Resource

Approval = Literal["Required", "NotRequired", "Denied"]
PublishApproval = Literal["Required", "NotRequired", "Denied", "OnRequest"]


class RoleBinding(Model):
    runtime_ref: RefField
    model_ref: RefField
    access_policy_ref: RefField | None = None
    concurrency: int = 1
    timeout: Duration | None = None
    stall_timeout: Duration | None = None
    alternate_model_refs: tuple[RefField, ...] = ()
    fallback_model_ref: RefField | None = None


class ProfileLimits(Model):
    max_repair_rounds: int = 3
    max_run_duration: Duration | None = None
    max_cloud_cost_usd: float | None = None


class Approvals(Model):
    plan: Approval = "NotRequired"
    scope_expansion: Approval = "Required"
    model_escalation: Approval = "Required"
    push: PublishApproval = "Required"
    pull_request: PublishApproval = "Required"
    merge: Approval = "Denied"


class AgentProfileSpec(Model):
    roles: dict[str, RoleBinding]
    policy_ref: RefField | None = None
    sandbox_policy_ref: RefField | None = None
    limits: ProfileLimits = ProfileLimits()
    approvals: Approvals = Approvals()


class AgentProfile(Resource):
    kind: Literal["AgentProfile"] = "AgentProfile"
    spec: AgentProfileSpec

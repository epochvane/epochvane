from datetime import UTC, datetime, timedelta

import pytest

from epochvane.config import YamlConfigurationProvider
from epochvane.policies import ToolAccessEvaluator, ToolRequest
from epochvane.resources import CapabilityLease, ToolAccessPolicy

NOW = datetime(2026, 12, 18, 12, tzinfo=UTC)
GRANTED = ("cluster-read",)


def request(tool: str, role: str = "planner", project: str = "platform-ops") -> ToolRequest:
    return ToolRequest("run-1", "task-1", project, role, "kubernetes", tool)


def lease(tools: list[str], created: datetime = NOW, expires: str = "15m") -> CapabilityLease:
    return CapabilityLease(
        metadata={"name": "lease-1", "creationTimestamp": created},
        spec={
            "runRef": "run-1",
            "taskRef": "task-1",
            "providerRef": "kubernetes",
            "tools": tools,
            "expiresAfter": expires,
        },
    )


@pytest.fixture
def policies(examples_dir) -> list[ToolAccessPolicy]:
    return YamlConfigurationProvider(examples_dir).load().all(ToolAccessPolicy)


def evaluator(policies, *leases) -> ToolAccessEvaluator:
    return ToolAccessEvaluator(policies, leases, clock=lambda: NOW)


def test_allows_listed_tool_with_constraints(policies):
    decision = evaluator(policies).evaluate(request("kubernetes.get_resource"), GRANTED)
    assert decision.allowed
    assert decision.constraints["namespaces"] == ["monitoring", "applications", "temporal"]


@pytest.mark.parametrize(
    ("req", "granted", "reason"),
    [
        (request("kubernetes.unknown"), GRANTED, "default"),
        (request("kubernetes.apply"), GRANTED, "mutations"),
        (request("kubernetes.get_resource", role="implementer"), GRANTED, "no applicable"),
        (request("kubernetes.get_resource", project="other"), GRANTED, "no applicable"),
        (request("kubernetes.get_resource"), (), "no applicable"),
    ],
)
def test_denies(policies, req, granted, reason):
    decision = evaluator(policies).evaluate(req, granted)
    assert decision.decision == "Deny"
    assert reason in decision.reason


def test_requires_approval_without_lease(policies):
    decision = evaluator(policies).evaluate(request("kubernetes.get_pod_logs"), GRANTED)
    assert decision.decision == "RequireApproval"
    assert decision.constraints["maxLines"] == 500


def test_active_lease_upgrades_approval(policies):
    active = lease(["kubernetes.get_pod_logs"])
    decision = evaluator(policies, active).evaluate(request("kubernetes.get_pod_logs"), GRANTED)
    assert decision.allowed
    assert decision.reason == "lease lease-1"


def test_expired_lease_is_ignored(policies):
    expired = lease(["kubernetes.get_pod_logs"], created=NOW - timedelta(minutes=16))
    decision = evaluator(policies, expired).evaluate(request("kubernetes.get_pod_logs"), GRANTED)
    assert decision.decision == "RequireApproval"


def test_lease_cannot_override_hard_deny(policies):
    decision = evaluator(policies, lease(["kubernetes.apply"])).evaluate(
        request("kubernetes.apply"), GRANTED
    )
    assert decision.decision == "Deny"


def test_deny_in_any_policy_wins(policies):
    permissive = ToolAccessPolicy(
        metadata={"name": "permissive"},
        spec={
            "providerRef": "kubernetes",
            "rules": [{"tools": ["kubernetes.apply"], "decision": "Allow"}],
        },
    )
    decision = evaluator([*policies, permissive]).evaluate(
        request("kubernetes.apply"), (*GRANTED, "permissive")
    )
    assert decision.decision == "Deny"


def test_catalogue_hides_denied_tools(policies):
    tools = ["kubernetes.get_resource", "kubernetes.get_pod_logs", "kubernetes.apply"]
    visible = evaluator(policies).catalogue(request(""), tools, GRANTED)
    assert visible == ["kubernetes.get_resource", "kubernetes.get_pod_logs"]


def test_explicit_allow_beats_another_policys_default(policies):
    extra = ToolAccessPolicy(
        metadata={"name": "extra"},
        spec={
            "providerRef": "kubernetes",
            "rules": [{"name": "scale", "tools": ["kubernetes.scale"], "decision": "Allow"}],
        },
    )
    decision = evaluator([*policies, extra]).evaluate(
        request("kubernetes.scale"), (*GRANTED, "extra")
    )
    assert decision.allowed
    assert decision.reason == "extra/scale"


def test_unnamed_rules_are_explicit(policies):
    extra = ToolAccessPolicy(
        metadata={"name": "extra"},
        spec={
            "providerRef": "kubernetes",
            "rules": [{"tools": ["kubernetes.scale"], "decision": "Allow"}],
        },
    )
    decision = evaluator([*policies, extra]).evaluate(
        request("kubernetes.scale"), (*GRANTED, "extra")
    )
    assert decision.allowed

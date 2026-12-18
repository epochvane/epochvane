from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from epochvane.resources import CapabilityLease, ToolAccessPolicy
from epochvane.resources.tools import Decision

from .leases import covering_lease


@dataclass(frozen=True)
class ToolRequest:
    run: str
    task: str
    project: str
    role: str
    provider: str
    tool: str


@dataclass(frozen=True)
class AccessDecision:
    decision: Decision
    reason: str
    constraints: Mapping[str, Any] = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.decision == "Allow"


@dataclass(frozen=True)
class _Verdict:
    decision: Decision
    policy: str
    rule: str
    constraints: Mapping[str, Any]
    explicit: bool = True


class ToolAccessEvaluator:
    def __init__(
        self,
        policies: Iterable[ToolAccessPolicy],
        leases: Iterable[CapabilityLease] = (),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._policies = {p.metadata.name: p for p in policies}
        self._leases = tuple(leases)
        self._clock = clock

    def evaluate(self, request: ToolRequest, granted: Iterable[str]) -> AccessDecision:
        verdicts = [_verdict(p, request.tool) for p in self._applicable(request, granted)]
        if not verdicts:
            return AccessDecision("Deny", "no applicable policy")
        verdicts = [v for v in verdicts if v.explicit] or verdicts

        if denial := _first(verdicts, "Deny"):
            return AccessDecision("Deny", _describe(denial))
        if allowance := _first(verdicts, "Allow"):
            return AccessDecision("Allow", _describe(allowance), allowance.constraints)

        pending = verdicts[0]
        lease = covering_lease(
            self._leases,
            run=request.run,
            task=request.task,
            provider=request.provider,
            tool=request.tool,
            now=self._clock(),
        )
        if lease:
            return AccessDecision("Allow", f"lease {lease.metadata.name}", pending.constraints)
        return AccessDecision("RequireApproval", _describe(pending), pending.constraints)

    def catalogue(
        self, request: ToolRequest, tools: Iterable[str], granted: Iterable[str]
    ) -> list[str]:
        granted = tuple(granted)
        return [
            tool
            for tool in tools
            if self.evaluate(replace(request, tool=tool), granted).decision != "Deny"
        ]

    def _applicable(self, request: ToolRequest, granted: Iterable[str]) -> list[ToolAccessPolicy]:
        return [
            policy
            for name in granted
            if (policy := self._policies.get(name))
            and policy.spec.provider_ref.name == request.provider
            and _matches(policy.spec.subjects.roles, request.role)
            and _matches(policy.spec.subjects.projects, request.project)
        ]


def _matches(allowed: list[str], value: str) -> bool:
    return not allowed or value in allowed


def _verdict(policy: ToolAccessPolicy, tool: str) -> _Verdict:
    name = policy.metadata.name
    for rule in policy.spec.rules:
        if tool in rule.tools:
            return _Verdict(rule.decision, name, rule.name or "rule", rule.constraints)
    return _Verdict(policy.spec.default_decision, name, "default", {}, explicit=False)


def _first(verdicts: list[_Verdict], decision: Decision) -> _Verdict | None:
    return next((v for v in verdicts if v.decision == decision), None)


def _describe(verdict: _Verdict) -> str:
    return f"{verdict.policy}/{verdict.rule}"

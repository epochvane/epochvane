from datetime import timedelta

import pytest
from pydantic import ValidationError

from epochvane.resources import AgentModel, AgentProfile, AgentRun, parse_resource
from epochvane.resources.profile import Approvals, ProfileLimits


def test_parses_kind_by_discriminator():
    resource = parse_resource(
        {
            "apiVersion": "epochvane.io/v1alpha1",
            "kind": "AgentModel",
            "metadata": {"name": "coder"},
            "spec": {"providerRef": "gateway", "model": "coder"},
        }
    )
    assert isinstance(resource, AgentModel)
    assert resource.spec.provider_ref.name == "gateway"
    assert resource.key == ("AgentModel", "default", "coder")


def test_model_vision_defaults_to_false_and_can_be_set():
    base = {
        "kind": "AgentModel",
        "metadata": {"name": "coder"},
        "spec": {"providerRef": "gateway", "model": "coder"},
    }
    assert parse_resource(base).spec.vision is False
    assert parse_resource({**base, "spec": {**base["spec"], "vision": True}}).spec.vision is True


def test_parses_durations():
    profile = parse_resource(
        {
            "kind": "AgentProfile",
            "metadata": {"name": "p"},
            "spec": {
                "roles": {"planner": {"runtimeRef": "r", "modelRef": "m"}},
                "limits": {"maxRunDuration": "4h"},
            },
        }
    )
    assert isinstance(profile, AgentProfile)
    assert profile.spec.limits.max_run_duration == timedelta(hours=4)


@pytest.mark.parametrize(
    "document",
    [
        {"kind": "Unknown", "metadata": {"name": "x"}, "spec": {}},
        {
            "apiVersion": "other/v1",
            "kind": "AgentModel",
            "metadata": {"name": "x"},
            "spec": {"providerRef": "p", "model": "m"},
        },
        {
            "kind": "AgentModel",
            "metadata": {"name": "x"},
            "spec": {"providerRef": "p", "model": "m", "typo": 1},
        },
    ],
)
def test_rejects_invalid_documents(document):
    with pytest.raises(ValidationError):
        parse_resource(document)


def test_run_continues_accepts_a_uid_and_rejects_bad_patterns():
    from epochvane.resources import parse_resource

    def document(continues: str) -> dict:
        return {
            "kind": "AgentRun",
            "metadata": {"name": "r", "namespace": "epochvane", "uid": "u-1"},
            "spec": {"projectRef": "p", "objective": "x", "continues": continues},
        }

    run = parse_resource(document("abc_123.x-y"))
    assert run.spec.continues == "abc_123.x-y"

    for bad in ("-leading", ".dot", "a b"):
        with pytest.raises(ValidationError):
            parse_resource(document(bad))


def test_plans_go_ahead_and_publishing_asks_by_default():
    profile = parse_resource(
        {
            "apiVersion": "epochvane.io/v1alpha1",
            "kind": "AgentProfile",
            "metadata": {"name": "p", "namespace": "epochvane"},
            "spec": {"roles": {"planner": {"runtimeRef": "r", "modelRef": "m"}}},
        }
    )
    assert isinstance(profile, AgentProfile)
    assert profile.spec.approvals.plan == "NotRequired"
    assert profile.spec.approvals.push == "Required"


def test_publish_approvals_accept_on_request():
    approvals = Approvals.model_validate({"push": "OnRequest", "pullRequest": "OnRequest"})
    assert approvals.push == "OnRequest"
    assert approvals.pull_request == "OnRequest"

    defaults = Approvals()
    assert defaults.push == "Required"
    assert defaults.pull_request == "Required"

    with pytest.raises(ValidationError):
        Approvals.model_validate({"plan": "OnRequest"})


def _run_with_branch(name: str) -> AgentRun:
    return AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u"},
        spec={"projectRef": "p", "objective": "o", "branch": name},
    )


@pytest.mark.parametrize("name", ["architect-step-3", "feature/a.b_c", "user/fix-1"])
def test_run_branch_accepts_valid_names(name):
    assert _run_with_branch(name).spec.branch == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "-x",
        "/x",
        "x/",
        ".x",
        "a/.b",
        "a..b",
        "a b",
        "a~1",
        "a:b",
        "a.lock",
        "a.lock/b",
        "a@{b",
        "@",
        "HEAD",
        "refs/heads/main",
        "a//b",
        "a.",
        "a\nb",
    ],
)
def test_run_branch_rejects_invalid_names(name):
    with pytest.raises(ValidationError):
        _run_with_branch(name)


def test_run_branch_defaults_to_none():
    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u"},
        spec={"projectRef": "p", "objective": "o"},
    )
    assert run.spec.branch is None


def test_profile_limits_check_each_task_defaults():
    limits = ProfileLimits()
    assert limits.check_each_task is False
    assert limits.max_plan_revisions == 3
    assert limits.max_repeated_test_runs == 6
    assert limits.max_scratch_files == 10


def test_profile_limits_check_each_task_camel_case():
    limits = ProfileLimits.model_validate(
        {
            "checkEachTask": True,
            "maxPlanRevisions": 1,
            "maxRepeatedTestRuns": 4,
            "maxScratchFiles": 2,
        }
    )
    assert limits.check_each_task is True
    assert limits.max_plan_revisions == 1
    assert limits.max_repeated_test_runs == 4
    assert limits.max_scratch_files == 2


def test_profile_limits_rejects_too_few_repeated_test_runs():
    with pytest.raises(ValidationError):
        ProfileLimits.model_validate({"maxRepeatedTestRuns": 1})

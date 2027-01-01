from datetime import timedelta

import pytest

from epochvane.config import YamlConfigurationProvider
from epochvane.resolution import ResolutionError, RunResolver
from epochvane.resolution.naming import branch_slug
from epochvane.resources import AgentRun


def make_run(uid: str | None = "uid-1", **spec) -> AgentRun:
    return AgentRun(
        metadata={"name": "review", "namespace": "epochvane", "uid": uid},
        spec={"projectRef": "platform-ops", "objective": "Review resources", **spec},
    )


@pytest.fixture
def resolver(examples_dir) -> RunResolver:
    return RunResolver(YamlConfigurationProvider(examples_dir).load())


def test_resolves_profile_from_project_default(resolver):
    snapshot = resolver.resolve(make_run())

    assert snapshot.profile_name == "private-development"
    assert snapshot.roles["implementer"].model_name == "local-coder"
    assert snapshot.roles["implementer"].provider_name == "gateway"
    assert snapshot.workflow_id == "epochvane/epochvane/uid-1"


def test_role_policies_are_limited_to_project_grants(resolver):
    snapshot = resolver.resolve(make_run())

    assert snapshot.roles["planner"].access_policies == ("cluster-read",)
    assert snapshot.roles["implementer"].access_policies == ()


def test_digest_is_deterministic_and_content_sensitive(resolver):
    first = resolver.resolve(make_run())
    assert first.digest == resolver.resolve(make_run()).digest
    assert first.digest != resolver.resolve(make_run(objective="Other")).digest


def test_missing_reference_raises(resolver):
    with pytest.raises(ResolutionError, match="AgentProfile"):
        resolver.resolve(make_run(profileRef="absent"))


def test_requires_uid(resolver):
    with pytest.raises(ResolutionError, match="uid"):
        resolver.resolve(make_run(uid=None))


def test_snapshot_round_trips_through_json(resolver):
    snapshot = resolver.resolve(make_run())
    restored = type(snapshot).model_validate_json(snapshot.model_dump_json())
    assert restored == snapshot
    assert restored.digest == snapshot.digest


def test_requires_planner_role(examples_dir, tmp_path):
    (tmp_path / "profile.yaml").write_text(
        "kind: AgentProfile\nmetadata: {name: no-planner, namespace: epochvane}\n"
        "spec: {roles: {implementer: {runtimeRef: opencode, modelRef: local-coder}}}\n"
    )
    store = YamlConfigurationProvider(examples_dir, tmp_path).load()
    with pytest.raises(ResolutionError, match="planner"):
        RunResolver(store).resolve(make_run(profileRef="no-planner"))


def test_roles_carry_timeouts_and_permitted_models(examples_dir, tmp_path):
    (tmp_path / "profile.yaml").write_text(
        "kind: AgentProfile\nmetadata: {name: patient, namespace: epochvane}\n"
        "spec:\n  roles:\n"
        "    planner: {runtimeRef: opencode, modelRef: local-planner, timeout: 2h,"
        " stallTimeout: 45m, fallbackModelRef: local-coder}\n"
        "    implementer: {runtimeRef: opencode, modelRef: local-coder}\n"
    )
    store = YamlConfigurationProvider(examples_dir, tmp_path).load()
    snapshot = RunResolver(store).resolve(make_run(profileRef="patient"))

    planner, implementer = snapshot.roles["planner"], snapshot.roles["implementer"]
    assert planner.timeout == timedelta(hours=2)
    assert planner.stall_timeout == timedelta(minutes=45)
    assert planner.fallback == "local-coder"
    assert planner.permitted_models == ("local-planner", "local-coder")
    assert implementer.timeout is None and implementer.stall_timeout is None
    assert implementer.permitted_models == ("local-coder", "local-planner")
    switched = planner.using("local-coder")
    assert (switched.model_name, switched.model.model) == ("local-coder", "coder")
    assert switched.timeout == planner.timeout


def test_existing_profiles_keep_their_defaults(resolver):
    role = resolver.resolve(make_run()).roles["reviewer"]
    assert (role.timeout, role.stall_timeout, role.fallback) == (None, None, None)


def test_a_role_can_run_on_another_permitted_model(resolver):
    snapshot = resolver.resolve(make_run(), {"implementer": "local-planner"})
    implementer = snapshot.roles["implementer"]
    assert implementer.model_name == "local-planner"
    assert implementer.model.model == "planner"
    assert "local-coder" in implementer.permitted_models
    assert "local-planner" not in [a.model_name for a in implementer.alternates]
    assert snapshot.roles["planner"].model_name == "local-planner"
    assert resolver.resolve(make_run(), {"implementer": "local-coder"}) == resolver.resolve(
        make_run()
    )


@pytest.mark.parametrize(
    ("models", "message"),
    [
        ({"implementer": "nope"}, "nope is not permitted for implementer; choose: local-coder"),
        ({"designer": "local-coder"}, "has no designer role"),
    ],
)
def test_a_model_the_role_does_not_permit_is_refused(resolver, models, message):
    with pytest.raises(ResolutionError, match=message):
        resolver.resolve(make_run(), models)


def test_requested_branch_is_the_snapshot_branch(resolver):
    assert resolver.resolve(make_run(branch="architect-step-3")).branch == "architect-step-3"


def test_generated_branch_without_requested_branch(resolver):
    snapshot = resolver.resolve(make_run())

    assert snapshot.branch.startswith(snapshot.project.publishing.branch_prefix)
    assert snapshot.branch.endswith("review-resources-uid-1")


def test_branch_slug_names_branch_after_objective(resolver):
    snapshot = resolver.resolve(
        make_run(objective="Can we improve how epochvane names its branches and PRs / MRs.")
    )

    assert snapshot.branch_slug == "improve-how-epochvane-names-its-branches"
    assert snapshot.branch.endswith("improve-how-epochvane-names-its-branches-uid-1")


def test_non_latin_objective_falls_back_to_run_name(resolver):
    snapshot = resolver.resolve(make_run(objective="これはテストです"))

    assert snapshot.branch_slug == ""
    assert snapshot.branch.endswith("review-uid-1")


def test_branch_slug_drops_urls_and_long_tokens():
    slug = branch_slug(
        "Fix crash https://example.com/issue/12345 averyverylongtokenover20charsxyz done"
    )

    assert slug == "fix-crash-done"
    assert "example" not in slug
    assert "averyverylongtokenover20charsxyz" not in slug


def test_branch_slug_redacts_password_value(resolver):
    snapshot = resolver.resolve(make_run(objective="Use password=hunter22 for the login test"))

    assert snapshot.branch_slug == "use-password-for-the-login-test"
    assert "hunter22" not in snapshot.branch
    assert "redacted" not in snapshot.branch


def test_branch_slug_redacts_aws_key_id(resolver):
    snapshot = resolver.resolve(
        make_run(objective="Fix login with AKIAIOSFODNN7EXAMPLE token handling")
    )

    assert snapshot.branch_slug == "fix-login-with-token-handling"
    assert "akiaiosfodnn7example" not in snapshot.branch
    assert "redacted" not in snapshot.branch


def test_snapshot_without_branch_slug_keeps_old_branch_name(resolver):
    snapshot = resolver.resolve(make_run()).model_copy(update={"branch_slug": ""})

    assert snapshot.branch.endswith("review-uid-1")


def test_requested_branch_is_unchanged_by_objective_slug(resolver):
    snapshot = resolver.resolve(
        make_run(
            branch="my-branch",
            objective="Can we improve how epochvane names its branches and PRs / MRs.",
        )
    )

    assert snapshot.branch == "my-branch"


def test_default_branch_is_refused(resolver):
    with pytest.raises(ResolutionError, match="default branch"):
        resolver.resolve(make_run(branch="main"))


def test_branch_with_continues_is_refused(resolver):
    with pytest.raises(ResolutionError, match="parent's branch"):
        resolver.resolve(make_run(branch="x", continues="u-0"))


def test_update_from_base_with_continues_resolves(resolver):
    snapshot = resolver.resolve(make_run(updateFromBase=True, continues="u-0"))

    assert snapshot.run.update_from_base is True


def test_update_from_base_without_continues_is_refused(resolver):
    with pytest.raises(ResolutionError, match="updateFromBase"):
        resolver.resolve(make_run(updateFromBase=True))

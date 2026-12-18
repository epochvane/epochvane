import pytest

from epochvane.config import YamlConfigurationProvider
from epochvane.resolution import ResolutionError, RunResolver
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
    assert snapshot.roles["implementer"].provider_name == "mac-studio"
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

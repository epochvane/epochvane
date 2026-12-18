import pytest

from epochvane.config import (
    ConfigurationError,
    DuplicateResource,
    ResourceNotFound,
    YamlConfigurationProvider,
)
from epochvane.resources import AgentModel, AgentProject


def test_loads_directory_of_multi_document_files(examples_dir):
    store = YamlConfigurationProvider(examples_dir).load()

    assert store.get(AgentProject, "platform-ops", "epochvane").spec.repository.provider == "Git"
    assert {m.metadata.name for m in store.all(AgentModel)} == {"local-coder", "local-planner"}


def test_missing_resource_raises(examples_dir):
    store = YamlConfigurationProvider(examples_dir).load()
    with pytest.raises(ResourceNotFound):
        store.get(AgentModel, "absent", "epochvane")


def test_invalid_document_reports_location(tmp_path):
    file = tmp_path / "bad.yaml"
    file.write_text("kind: AgentModel\nmetadata: {name: x}\nspec: {}\n")
    with pytest.raises(ConfigurationError, match=r"bad\.yaml\[0\]"):
        YamlConfigurationProvider(file).load()


def test_duplicate_resource_rejected(tmp_path):
    doc = "kind: AgentModel\nmetadata: {name: x}\nspec: {providerRef: p, model: m}\n"
    file = tmp_path / "dup.yaml"
    file.write_text(f"{doc}---\n{doc}")
    with pytest.raises(DuplicateResource):
        YamlConfigurationProvider(file).load()


def test_interpolates_environment_variables(tmp_path):
    file = tmp_path / "model.yaml"
    file.write_text(
        "kind: AgentModel\nmetadata: {name: x}\n"
        "spec: {providerRef: '${PROVIDER}', model: '${MODEL:-coder}'}\n"
    )
    store = YamlConfigurationProvider(file, environ={"PROVIDER": "p"}).load()
    model = store.get(AgentModel, "x", "default")
    assert (model.spec.provider_ref.name, model.spec.model) == ("p", "coder")

    with pytest.raises(ConfigurationError, match="PROVIDER"):
        YamlConfigurationProvider(file, environ={}).load()

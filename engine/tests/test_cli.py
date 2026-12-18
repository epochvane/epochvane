import json

import pytest
from typer.testing import CliRunner

from epochvane.cli import main
from epochvane.cli.main import app
from epochvane.sandboxes import DockerLimits

runner = CliRunner()


def test_validate_counts_kinds(examples_dir):
    result = runner.invoke(app, ["validate", str(examples_dir / "epochvane.yaml")])
    assert result.exit_code == 0, result.output
    assert "AgentModel: 2" in result.output
    assert "ToolAccessPolicy: 1" in result.output


def test_resolve_mints_uid_and_prints_snapshot(examples_dir):
    result = runner.invoke(
        app,
        [
            "resolve",
            str(examples_dir / "slugify-truncate.yaml"),
            "--config",
            str(examples_dir / "epochvane.yaml"),
        ],
    )
    assert result.exit_code == 0, result.output
    snapshot = json.loads(result.output)
    assert snapshot["uid"]
    assert snapshot["profileName"] == "private-development"


class Recorder:
    def __init__(self) -> None:
        self.calls = {}

    def record(self, name, result=None):
        def call(*args, **kwargs):
            self.calls[name] = (args, kwargs)
            return result

        return call


@pytest.fixture
def offline(monkeypatch):
    recorder = Recorder()

    async def connect(address, namespace="default"):
        recorder.calls["connect"] = ((address, namespace), {})

    class Worker:
        async def run(self):
            return None

    monkeypatch.setattr(main, "connect", connect)
    monkeypatch.setattr(main, "build_worker", recorder.record("build_worker", Worker()))
    monkeypatch.setattr(main, "DockerSandboxProvider", recorder.record("docker"))
    return recorder


def test_worker_sandbox_defaults_are_unchanged(offline, tmp_path):
    result = runner.invoke(app, ["worker", "--sandbox", "docker", "--workspaces", str(tmp_path)])
    assert result.exit_code == 0, result.output
    _, network, limits = offline.calls["docker"][0]
    assert (network, limits) == ("bridge", DockerLimits())


def test_worker_sandbox_network_and_limits_from_env(offline, tmp_path):
    env = {
        "EPOCHVANE_SANDBOX_NETWORK": "sandboxes",
        "EPOCHVANE_SANDBOX_CPUS": "1.5",
        "EPOCHVANE_SANDBOX_MEMORY": "2g",
    }
    args = ["worker", "--sandbox", "docker", "--workspaces", str(tmp_path)]
    result = runner.invoke(app, args, env=env)
    assert result.exit_code == 0, result.output
    _, network, limits = offline.calls["docker"][0]
    assert network == "sandboxes"
    assert (limits.cpus, limits.memory) == ("1.5", "2g")


def test_worker_sandbox_options_override_env(offline, tmp_path):
    args = ["worker", "--sandbox", "docker", "--workspaces", str(tmp_path)]
    args += ["--sandbox-network", "none", "--sandbox-cpus", "1", "--sandbox-memory", "512m"]
    result = runner.invoke(app, args, env={"EPOCHVANE_SANDBOX_NETWORK": "bridge"})
    assert result.exit_code == 0, result.output
    _, network, limits = offline.calls["docker"][0]
    assert (network, limits.cpus, limits.memory) == ("none", "1", "512m")

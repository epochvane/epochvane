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


ENV = (
    "TEMPORAL_ADDRESS",
    "TEMPORAL_NAMESPACE",
    "EPOCHVANE_SANDBOX_NETWORK",
    "EPOCHVANE_SANDBOX_CPUS",
    "EPOCHVANE_SANDBOX_MEMORY",
)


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
    for name in ENV:
        monkeypatch.delenv(name, raising=False)

    async def connect(address, namespace="default"):
        recorder.calls["connect"] = ((address, namespace), {})
        return Client()

    class Handle:
        async def signal(self, *_):
            return None

    class Client:
        def get_workflow_handle(self, workflow_id):
            return Handle()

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


def test_commands_connect_to_the_configured_namespace(offline, tmp_path):
    worker = ["worker", "--workspaces", str(tmp_path)]
    decide = ["decide", "wf", "plan-1", "--approve"]
    for args in (worker, decide):
        result = runner.invoke(app, args, env={"TEMPORAL_NAMESPACE": "epochvane"})
        assert result.exit_code == 0, result.output
        assert offline.calls["connect"][0] == ("localhost:7233", "epochvane")

    result = runner.invoke(app, [*decide, "--namespace", "other"])
    assert offline.calls["connect"][0] == ("localhost:7233", "other")
    runner.invoke(app, decide)
    assert offline.calls["connect"][0] == ("localhost:7233", "default")


def test_namespace_option_is_offered_by_every_connecting_command():
    for command in ("run", "status", "decide", "worker", "serve"):
        result = runner.invoke(app, [command, "--help"], env={"COLUMNS": "200"})
        assert "--namespace" in result.output
        assert "TEMPORAL_NAMESPACE" in result.output

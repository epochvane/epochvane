import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from epochvane.cli import main
from epochvane.cli.main import app
from epochvane.sandboxes import DockerLimits

runner = CliRunner()

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"pixels"


def _write_image(tmp_path, name="page.png", data=PNG_BYTES):
    path = tmp_path / name
    path.write_bytes(data)
    return path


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
    "EPOCHVANE_MODEL_PROXY_LISTEN",
    "EPOCHVANE_MODEL_PROXY_URL",
    "EPOCHVANE_ALLOW_BRIDGE_NETWORK",
)
NETWORKS = {"bridge", "host", "sandboxes", "none"}
DOCKER = ["--sandbox", "docker", "--model-proxy-url", "http://10.0.0.1:8788"]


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
        async def signal(self, *args):
            recorder.calls["signal"] = (args, {})

    class Client:
        def get_workflow_handle(self, workflow_id):
            return Handle()

    class Worker:
        async def run(self):
            return None

    async def serve_proxy(proxy, host, port):
        recorder.calls["proxy"] = ((proxy, host, port), {})

    monkeypatch.setattr(main.ModelProxy, "serve", serve_proxy)
    monkeypatch.setattr(main, "connect", connect)
    monkeypatch.setattr(main, "build_worker", recorder.record("build_worker", Worker()))
    monkeypatch.setattr(main, "DockerSandboxProvider", recorder.record("docker"))
    monkeypatch.setattr(main, "docker_network_exists", lambda name: name in NETWORKS)
    return recorder


def test_worker_refuses_the_default_bridge_network(offline, tmp_path):
    result = runner.invoke(app, ["worker", *DOCKER, "--workspaces", str(tmp_path)])
    assert result.exit_code != 0
    assert "--allow-bridge-network" in result.output
    assert "docker" not in offline.calls


def test_worker_allows_bridge_when_opted_in(offline, tmp_path):
    args = ["worker", *DOCKER, "--workspaces", str(tmp_path)]
    for extra, env in (
        ([], {"EPOCHVANE_ALLOW_BRIDGE_NETWORK": "1"}),
        (["--allow-bridge-network"], {}),
    ):
        result = runner.invoke(app, [*args, *extra], env=env)
        assert result.exit_code == 0, result.output
        _, network, limits = offline.calls["docker"][0]
        assert (network, limits) == ("bridge", DockerLimits())


def test_worker_accepts_a_named_network(offline, tmp_path):
    args = ["worker", *DOCKER, "--workspaces", str(tmp_path), "--sandbox-network", "sandboxes"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert offline.calls["docker"][0][1] == "sandboxes"


@pytest.mark.parametrize("network", ["missing", "host"])
def test_worker_refuses_missing_and_host_networks(offline, tmp_path, network):
    args = ["worker", *DOCKER, "--workspaces", str(tmp_path), "--sandbox-network", network]
    result = runner.invoke(app, args, env={"EPOCHVANE_ALLOW_BRIDGE_NETWORK": "1"})
    assert result.exit_code != 0
    assert "docker" not in offline.calls


def test_worker_sandbox_network_and_limits_from_env(offline, tmp_path):
    env = {
        "EPOCHVANE_SANDBOX_NETWORK": "sandboxes",
        "EPOCHVANE_SANDBOX_CPUS": "1.5",
        "EPOCHVANE_SANDBOX_MEMORY": "2g",
    }
    args = ["worker", *DOCKER, "--workspaces", str(tmp_path)]
    result = runner.invoke(app, args, env=env)
    assert result.exit_code == 0, result.output
    _, network, limits = offline.calls["docker"][0]
    assert network == "sandboxes"
    assert (limits.cpus, limits.memory) == ("1.5", "2g")


def test_worker_sandbox_options_override_env(offline, tmp_path):
    args = ["worker", *DOCKER, "--workspaces", str(tmp_path)]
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
    for command in ("run", "status", "decide", "guide", "stop", "worker", "serve"):
        result = runner.invoke(app, [command, "--help"], env={"COLUMNS": "200"})
        assert "--namespace" in result.output
        assert "TEMPORAL_NAMESPACE" in result.output


def test_docker_worker_requires_a_reachable_model_proxy_url(offline, tmp_path):
    args = ["worker", "--sandbox", "docker", "--sandbox-network", "sandboxes"]
    result = runner.invoke(app, [*args, "--workspaces", str(tmp_path)])
    assert result.exit_code != 0
    assert "--model-proxy-url" in result.output
    assert "docker" not in offline.calls


def test_worker_serves_the_model_proxy_on_the_listen_address(offline, tmp_path):
    env = {
        "EPOCHVANE_MODEL_PROXY_LISTEN": "10.0.0.1:9000",
        "EPOCHVANE_MODEL_PROXY_URL": "http://10.0.0.1:9000",
    }
    result = runner.invoke(app, ["worker", "--workspaces", str(tmp_path)], env=env)
    assert result.exit_code == 0, result.output
    _, host, port = offline.calls["proxy"][0]
    assert (host, port) == ("10.0.0.1", 9000)


def test_worker_rejects_a_malformed_listen_address(offline, tmp_path):
    args = ["worker", "--workspaces", str(tmp_path), "--model-proxy-listen", "nowhere"]
    result = runner.invoke(app, args)
    assert result.exit_code != 0
    assert "HOST:PORT" in result.output


def test_guide_and_stop_signal_the_run(offline):
    result = runner.invoke(app, ["guide", "wf", "Keep it short", "--interrupt"])
    assert result.exit_code == 0, result.output
    (signal, guidance), _ = offline.calls["signal"]
    assert signal is main.AgentRunWorkflow.guide
    assert (guidance.text, guidance.interrupt) == ("Keep it short", True)

    assert runner.invoke(app, ["stop", "wf"]).exit_code == 0
    (signal, _), _ = offline.calls["signal"]
    assert signal is main.AgentRunWorkflow.stop


def test_decide_can_retry_a_failed_step_with_another_model(offline):
    args = ["decide", "wf", "failure-1", "--approve", "--model", "local-coder"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    (_, decision), _ = offline.calls["signal"]
    assert (decision.id, decision.approved, decision.model) == ("failure-1", True, "local-coder")


def test_resolve_takes_a_permitted_model_per_role(examples_dir):
    base = ["resolve", str(examples_dir / "slugify-truncate.yaml")]
    config = ["--config", str(examples_dir / "epochvane.yaml")]
    result = runner.invoke(app, [*base, *config, "--model", "implementer=local-planner"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["roles"]["implementer"]["modelName"] == "local-planner"

    refused = runner.invoke(app, [*base, *config, "--model", "implementer=nope"])
    assert refused.exit_code != 0
    assert "not permitted" in refused.output
    malformed = runner.invoke(app, [*base, *config, "--model", "implementer"])
    assert malformed.exit_code != 0


def test_resolve_takes_a_branch(examples_dir):
    base = ["resolve", str(examples_dir / "slugify-truncate.yaml")]
    config = ["--config", str(examples_dir / "epochvane.yaml")]
    result = runner.invoke(app, [*base, *config, "--branch", "architect-step-3"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["run"]["branch"] == "architect-step-3"

    default = runner.invoke(app, [*base, *config, "--branch", "main"])
    assert default.exit_code != 0
    assert "default branch" in default.output

    invalid = runner.invoke(app, [*base, *config, "--branch", "a..b"])
    assert invalid.exit_code != 0
    assert "not a valid branch name" in invalid.output


def test_run_reports_continuation_errors(offline, examples_dir, tmp_path, monkeypatch):
    from epochvane.orchestration import ContinuationError, ParentStillRunning

    run_file = tmp_path / "run.yaml"
    run_file.write_text(
        "apiVersion: epochvane.io/v1alpha1\n"
        "kind: AgentRun\n"
        "metadata:\n  name: child\n  namespace: epochvane\n"
        "spec:\n  projectRef: platform-ops\n  objective: do it\n  continues: u-0\n"
    )
    args = ["run", str(run_file), "--config", str(examples_dir / "epochvane.yaml")]

    async def raise_continuation(client, snapshot):
        raise ContinuationError("cannot continue u-0: no run with that id exists")

    monkeypatch.setattr(main, "start_run", raise_continuation)
    result = runner.invoke(app, args)
    assert result.exit_code != 0
    assert "no run with that id exists" in result.output

    async def raise_still_running(client, snapshot):
        raise ParentStillRunning("run u-0 is still running")

    monkeypatch.setattr(main, "start_run", raise_still_running)
    result = runner.invoke(app, args)
    assert result.exit_code != 0
    assert "still running" in result.output


def test_run_reports_branch_refusals(offline, examples_dir, monkeypatch):
    from epochvane.orchestration import BranchRefused

    args = [
        "run",
        str(examples_dir / "slugify-truncate.yaml"),
        "--config",
        str(examples_dir / "epochvane.yaml"),
        "--branch",
        "x",
    ]

    async def raise_refused(client, snapshot):
        raise BranchRefused("branch x already has commits")

    monkeypatch.setattr(main, "start_run", raise_refused)
    result = runner.invoke(app, args)
    assert result.exit_code != 0
    assert "branch x already has commits" in result.output


def test_guide_attaches_an_image(offline, tmp_path):
    image = _write_image(tmp_path)
    events = tmp_path / "events"
    result = runner.invoke(
        app,
        [
            "guide",
            "epochvane/epochvane/u-1",
            "Match this",
            "--attach",
            str(image),
            "--events",
            str(events),
        ],
    )
    assert result.exit_code == 0, result.output
    (signal, guidance), _ = offline.calls["signal"]
    assert signal is main.AgentRunWorkflow.guide
    assert guidance.text == "Match this"
    assert len(guidance.attachments) == 1
    attachment = guidance.attachments[0]
    assert (attachment.name, attachment.mime_type, attachment.size) == (
        "page.png",
        "image/png",
        len(PNG_BYTES),
    )
    stored = list((events / "attachments" / "u-1").iterdir())
    assert len(stored) == 1
    assert stored[0].read_bytes() == PNG_BYTES


def test_guide_refuses_an_unsupported_attachment(offline, tmp_path):
    image = _write_image(tmp_path, name="page.svg", data=b"<svg/>")
    result = runner.invoke(
        app,
        [
            "guide",
            "epochvane/epochvane/u-1",
            "Match this",
            "--attach",
            str(image),
            "--events",
            str(tmp_path / "events"),
        ],
    )
    assert result.exit_code != 0
    assert "only PNG, JPEG, WebP and GIF images can be attached" in result.output
    assert "signal" not in offline.calls


def test_run_attaches_an_image(offline, examples_dir, tmp_path, monkeypatch):
    image = _write_image(tmp_path)
    events = tmp_path / "events"
    snapshots = []

    async def record_start(client, snapshot):
        snapshots.append(snapshot)
        return SimpleNamespace(id="epochvane/epochvane/u-1")

    monkeypatch.setattr(main, "start_run", record_start)
    result = runner.invoke(
        app,
        [
            "run",
            str(examples_dir / "slugify-truncate.yaml"),
            "--config",
            str(examples_dir / "epochvane.yaml"),
            "--attach",
            str(image),
            "--events",
            str(events),
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.strip() == "epochvane/epochvane/u-1"
    assert len(snapshots) == 1
    snapshot = snapshots[0]
    assert len(snapshot.attachments) == 1
    attachment = snapshot.attachments[0]
    assert (attachment.name, attachment.mime_type, attachment.size) == (
        "page.png",
        "image/png",
        len(PNG_BYTES),
    )
    assert (events / "attachments" / snapshot.uid).is_dir()


def test_run_discards_attachments_when_start_is_refused(
    offline, examples_dir, tmp_path, monkeypatch
):
    from epochvane.orchestration import BranchRefused

    image = _write_image(tmp_path)
    events = tmp_path / "events"
    uids = []

    async def raise_refused(client, snapshot):
        uids.append(snapshot.uid)
        raise BranchRefused("branch x already has commits")

    monkeypatch.setattr(main, "start_run", raise_refused)
    result = runner.invoke(
        app,
        [
            "run",
            str(examples_dir / "slugify-truncate.yaml"),
            "--config",
            str(examples_dir / "epochvane.yaml"),
            "--branch",
            "x",
            "--attach",
            str(image),
            "--events",
            str(events),
        ],
    )
    assert result.exit_code != 0
    assert "branch x already has commits" in result.output
    assert len(uids) == 1
    assert not (events / "attachments" / uids[0]).exists()


def test_check_access_fails_with_the_fix(tmp_path):
    config = tmp_path / "project.yaml"
    config.write_text(
        "apiVersion: epochvane.io/v1alpha1\nkind: AgentProject\n"
        "metadata: {name: shop, namespace: epochvane}\n"
        "spec:\n  repository: {provider: GitHub, url: 'https://github.com/acme/shop.git', "
        "credentialsRef: shop-repo}\n  defaultProfileRef: any\n"
    )
    result = CliRunner().invoke(app, ["check-access", "-c", str(config)])
    assert result.exit_code == 1
    assert "SHOP_REPO_TOKEN" in result.output
    assert CliRunner().invoke(app, ["check-access", "-c", str(config), "-p", "no"]).exit_code == 2

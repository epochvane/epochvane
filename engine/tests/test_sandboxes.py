import shutil
import subprocess
from datetime import timedelta

import pytest

from epochvane.sandboxes import (
    DockerSandboxProvider,
    LocalSandboxProvider,
    SandboxRequest,
    docker_network_exists,
)

IMAGE = "epochvane/capsule:dev"


def image_available() -> bool:
    if not shutil.which("docker"):
        return False
    probe = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True)
    return probe.returncode == 0


def request(workspace) -> SandboxRequest:
    return SandboxRequest(template="local", run="run-1", step="plan", workspace=str(workspace))


async def test_exec_runs_in_workspace_with_env(tmp_path):
    provider = LocalSandboxProvider()
    sandbox = await provider.claim(request(tmp_path))

    result = await provider.exec(sandbox, ["sh", "-c", "pwd; echo $GREETING"], {"GREETING": "hi"})

    assert result.ok
    assert result.stdout.split() == [str(tmp_path.resolve()), "hi"]
    assert sandbox.name == "run-1-plan"


async def test_exec_times_out(tmp_path):
    provider = LocalSandboxProvider()
    sandbox = await provider.claim(request(tmp_path))
    result = await provider.exec(sandbox, ["sleep", "5"], timeout=timedelta(milliseconds=100))
    assert result.exit_code == 124


async def test_a_timeout_keeps_the_partial_output(tmp_path):
    provider = LocalSandboxProvider()
    sandbox = await provider.claim(request(tmp_path))
    script = "echo started; echo warming >&2; sleep 5"
    result = await provider.exec(sandbox, ["sh", "-c", script], timeout=timedelta(seconds=1))
    assert result.exit_code == 124
    assert result.stdout == "started\n"
    assert result.stderr == "warming\ntimed out"


async def test_local_sandboxes_expose_the_state_path(tmp_path):
    with_state = request(tmp_path).model_copy(update={"state_path": str(tmp_path / "state")})
    sandbox = await LocalSandboxProvider().claim(with_state)
    assert sandbox.state == str(tmp_path / "state")


def test_docker_mounts_agent_state_writable_and_apart_from_the_workspace(tmp_path):
    state = tmp_path / "ws.state" / "plan"
    with_state = request(tmp_path).model_copy(update={"state_path": str(state)})
    args = DockerSandboxProvider(IMAGE).run_args("epochvane-x", with_state)
    mount = f"{state}:/var/lib/epochvane"
    assert args[args.index(mount) - 1] == "--volume"


async def test_claim_requires_existing_workspace(tmp_path):
    with pytest.raises(FileNotFoundError):
        await LocalSandboxProvider().claim(request(tmp_path / "absent"))


async def test_exec_streams_lines(tmp_path):
    provider = LocalSandboxProvider()
    sandbox = await provider.claim(request(tmp_path))
    lines = []

    async def collect(line):
        lines.append(line)

    await provider.exec(sandbox, ["sh", "-c", "echo one; echo two"], on_line=collect)
    assert lines == ["one", "two"]


def test_docker_run_args_are_hardened(tmp_path):
    args = DockerSandboxProvider(IMAGE).run_args("epochvane-x", request(tmp_path))
    for flag in ("--read-only", "no-new-privileges", "ALL", f"{tmp_path}:/workspace"):
        assert flag in args


@pytest.mark.skipif(not image_available(), reason=f"docker image {IMAGE} not available")
async def test_docker_sandbox_shares_workspace(tmp_path):
    provider = DockerSandboxProvider(IMAGE)
    sandbox = await provider.claim(request(tmp_path))
    try:
        result = await provider.exec(sandbox, ["sh", "-c", "echo hi > out.txt; cat out.txt"])
        assert result.stdout.strip() == "hi"
        assert (tmp_path / "out.txt").read_text().strip() == "hi"
        assert not (await provider.exec(sandbox, ["touch", "/etc/x"])).ok
    finally:
        await provider.release(sandbox)


def test_docker_mounts_read_only_paths_at_the_same_location(tmp_path):
    git_dir = str(tmp_path / "ws.git")
    with_git = request(tmp_path).model_copy(update={"read_only_paths": (git_dir,)})
    args = DockerSandboxProvider(IMAGE).run_args("epochvane-x", with_git)
    assert args[args.index(f"{git_dir}:{git_dir}:ro") - 1] == "--volume"
    assert f"{tmp_path}:/workspace" in args


def test_docker_network_exists_reflects_docker_network_inspect():
    assert docker_network_exists("sandboxes", docker="true")
    assert not docker_network_exists("sandboxes", docker="false")

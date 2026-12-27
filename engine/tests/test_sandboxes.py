import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from epochvane.sandboxes import (
    DockerSandboxProvider,
    LocalSandboxProvider,
    Sandbox,
    SandboxError,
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


def test_docker_mounts_attachments_read_only(tmp_path):
    attachments = tmp_path / "attachments"
    with_attachments = request(tmp_path).model_copy(update={"attachments_path": str(attachments)})
    args = DockerSandboxProvider(IMAGE).run_args("epochvane-x", with_attachments)
    mount = f"{attachments}:/attachments:ro"
    assert args[args.index(mount) - 1] == "--volume"


def test_docker_run_args_omit_attachments_when_unset(tmp_path):
    args = DockerSandboxProvider(IMAGE).run_args("epochvane-x", request(tmp_path))
    assert not any("/attachments" in arg for arg in args)


async def test_local_sandboxes_expose_the_attachments_path(tmp_path):
    attachments = tmp_path / "attachments"
    with_attachments = request(tmp_path).model_copy(update={"attachments_path": str(attachments)})
    sandbox = await LocalSandboxProvider().claim(with_attachments)
    assert sandbox.attachments == str(attachments)


async def test_docker_claim_exposes_attachments_path(tmp_path):
    docker, _log = _recording_docker(tmp_path)
    attachments = tmp_path / "attachments"
    with_attachments = request(tmp_path).model_copy(update={"attachments_path": str(attachments)})
    sandbox = await DockerSandboxProvider(IMAGE, docker=docker).claim(with_attachments)
    assert sandbox.attachments == "/attachments"
    without = await DockerSandboxProvider(IMAGE, docker=docker).claim(request(tmp_path))
    assert without.attachments is None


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


def _recording_docker(tmp_path):
    log = tmp_path / "docker.log"
    script = tmp_path / "docker"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > {log}\n'
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "--env-file" ]; then\n'
        f'    stat -c %a "$2" 2>/dev/null >> {log} || stat -f %Lp "$2" >> {log}\n'
        f'    cat "$2" >> {log}; echo "$2" > {log}.path\n'
        "  fi\n"
        "  shift\n"
        "done\n"
    )
    script.chmod(0o755)
    return str(script), log


async def test_exec_passes_the_environment_through_a_private_file(tmp_path):
    docker, log = _recording_docker(tmp_path)
    provider = DockerSandboxProvider(IMAGE, docker=docker)
    sandbox = Sandbox(name="epochvane-x", template="t", workspace="/workspace")
    secret = '{"apiKey":"epv_secret_token"}'

    result = await provider.exec(sandbox, ["true"], {"OPENCODE_CONFIG_CONTENT": secret, "A": "b"})

    assert result.ok
    recorded = log.read_text().splitlines()
    argv = recorded[: recorded.index("true") + 1]
    assert "--env-file" in argv
    assert "--env" not in argv
    assert not any("epv_secret_token" in arg for arg in argv)
    assert recorded[len(argv)] == "600"
    assert f"OPENCODE_CONFIG_CONTENT={secret}" in recorded
    assert "A=b" in recorded
    assert not Path((tmp_path / "docker.log.path").read_text().strip()).exists()


async def test_exec_without_environment_has_no_env_file(tmp_path):
    docker, log = _recording_docker(tmp_path)
    provider = DockerSandboxProvider(IMAGE, docker=docker)
    sandbox = Sandbox(name="epochvane-x", template="t", workspace="/workspace")
    await provider.exec(sandbox, ["true"])
    assert "--env-file" not in log.read_text().splitlines()


@pytest.mark.parametrize("env", [{"A": "one\ntwo"}, {"BAD KEY": "x"}, {"#A": "x"}])
async def test_environment_that_an_env_file_cannot_carry_is_refused(tmp_path, env):
    docker, log = _recording_docker(tmp_path)
    provider = DockerSandboxProvider(IMAGE, docker=docker)
    sandbox = Sandbox(name="epochvane-x", template="t", workspace="/workspace")
    with pytest.raises(SandboxError, match="cannot pass environment variable"):
        await provider.exec(sandbox, ["true"], env)
    assert not log.exists()

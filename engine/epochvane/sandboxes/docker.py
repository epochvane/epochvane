import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

from .process import LineHandler, run_process
from .provider import ExecResult, Sandbox, SandboxRequest

WORKSPACE = "/workspace"
STATE = "/var/lib/epochvane"


class SandboxError(RuntimeError):
    pass


@dataclass(frozen=True)
class DockerLimits:
    cpus: str = "2"
    memory: str = "4g"
    pids: int = 512


class DockerSandboxProvider:
    def __init__(
        self,
        image: str,
        network: str = "bridge",
        limits: DockerLimits = DockerLimits(),
        docker: str = "docker",
    ) -> None:
        self._image = image
        self._network = network
        self._limits = limits
        self._docker = docker

    async def claim(self, request: SandboxRequest) -> Sandbox:
        name = f"epochvane-{request.name}"
        await self._docker_run("rm", "--force", name)
        await self._docker_run(*self.run_args(name, request), check=True)
        state = STATE if request.state_path else None
        return Sandbox(name=name, template=request.template, workspace=WORKSPACE, state=state)

    async def exec(
        self,
        sandbox: Sandbox,
        argv: Sequence[str],
        env: Mapping[str, str] | None = None,
        timeout: timedelta | None = None,
        on_line: LineHandler | None = None,
    ) -> ExecResult:
        env_args = [
            arg for key, value in (env or {}).items() for arg in ("--env", f"{key}={value}")
        ]
        command = [self._docker, "exec", "--workdir", WORKSPACE, *env_args, sandbox.name, *argv]
        return await run_process(command, timeout=timeout, on_line=on_line)

    async def release(self, sandbox: Sandbox) -> None:
        await self._docker_run("rm", "--force", sandbox.name)

    def run_args(self, name: str, request: SandboxRequest) -> list[str]:
        read_only = [
            arg for path in request.read_only_paths for arg in ("--volume", f"{path}:{path}:ro")
        ]
        state = ["--volume", f"{request.state_path}:{STATE}"] if request.state_path else []
        return [
            "run",
            "--detach",
            "--init",
            "--name",
            name,
            "--label",
            f"epochvane.io/run={request.run}",
            "--label",
            f"epochvane.io/step={request.step}",
            "--network",
            self._network,
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
            "--tmpfs",
            "/tmp:exec,mode=1777",
            "--env",
            "HOME=/tmp/home",
            "--cpus",
            self._limits.cpus,
            "--memory",
            self._limits.memory,
            "--pids-limit",
            str(self._limits.pids),
            "--volume",
            f"{request.workspace}:{WORKSPACE}",
            *read_only,
            *state,
            "--workdir",
            WORKSPACE,
            self._image,
            "sleep",
            "infinity",
        ]

    async def _docker_run(self, *args: str, check: bool = False) -> ExecResult:
        result = await run_process([self._docker, *args])
        if check and not result.ok:
            raise SandboxError(f"docker {args[0]} failed: {result.stderr.strip()}")
        return result


def docker_network_exists(network: str, docker: str = "docker") -> bool:
    probe = subprocess.run([docker, "network", "inspect", network], capture_output=True)
    return probe.returncode == 0

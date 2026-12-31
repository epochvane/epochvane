import asyncio
import base64
import mimetypes
import os
import uuid
from collections import Counter
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from pydantic import ValidationError

from epochvane.api import create_app
from epochvane.attachments import Attachment, AttachmentError, AttachmentStore, AttachmentUpload
from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore, Redactor
from epochvane.models import ModelProxy
from epochvane.orchestration import (
    AgentRunWorkflow,
    BranchError,
    ContinuationError,
    Decision,
    Guidance,
    RunActivities,
    StopRequest,
    build_worker,
    connect,
    start_run,
)
from epochvane.resolution import ResolutionError, RunResolver, RunSnapshot
from epochvane.resources import AgentProject, AgentRun
from epochvane.resources.run import AgentRunSpec
from epochvane.runtimes import ClaudeCodeRuntime, OpenCodeRuntime, ScriptedRuntime
from epochvane.sandboxes import (
    DockerLimits,
    DockerSandboxProvider,
    LocalSandboxProvider,
    SandboxProvider,
    docker_network_exists,
)
from epochvane.scm import check_access as access_results

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)

ConfigOption = Annotated[list[Path], typer.Option("--config", "-c", exists=True)]
ModelsOption = Annotated[
    list[str] | None,
    typer.Option("--model", "-m", help="role=AgentModel; a permitted model for that role"),
]
BranchOption = Annotated[
    str | None, typer.Option(help="Publish to this branch instead of a generated one")
]
AddressOption = Annotated[str, typer.Option(envvar="TEMPORAL_ADDRESS")]
NamespaceOption = Annotated[str, typer.Option(envvar="TEMPORAL_NAMESPACE")]
EventsOption = Annotated[Path, typer.Option(envvar="EPOCHVANE_EVENTS")]
AttachOption = Annotated[
    list[Path] | None,
    typer.Option(
        "--attach",
        exists=True,
        dir_okay=False,
        help="Attach a PNG, JPEG, WebP or GIF image (repeatable)",
    ),
]
DEFAULT_EVENTS = Path(".epochvane/events")


class SandboxKind(StrEnum):
    LOCAL = "local"
    DOCKER = "docker"


@app.command()
def validate(paths: Annotated[list[Path], typer.Argument(exists=True)]) -> None:
    store = YamlConfigurationProvider(*paths).load()
    counts = Counter(resource.kind for resource in store)
    for kind, count in sorted(counts.items()):
        typer.echo(f"{kind}: {count}")


@app.command("check-access")
def check_access(
    config: ConfigOption,
    project: Annotated[
        list[str] | None, typer.Option("--project", "-p", help="Only this project (repeatable)")
    ] = None,
) -> None:
    """Try each project's clone, push, change request and check access. Run it as the worker's
    user with the worker's environment. Nothing is pushed or opened."""
    projects = [p for p in YamlConfigurationProvider(*config).load().all(AgentProject)]
    unknown = set(project or ()) - {p.metadata.name for p in projects}
    if unknown:
        raise typer.BadParameter(f"no such project: {', '.join(sorted(unknown))}")
    chosen = [p for p in projects if not project or p.metadata.name in project]
    marks = {"ok": "ok     ", "warning": "warning", "failed": "FAILED "}

    async def check() -> bool:
        passed = True
        for found in sorted(chosen, key=lambda p: p.metadata.name):
            repository = found.spec.repository
            typer.echo(f"{found.metadata.name}  {repository.provider}  {repository.url}")
            async for result in access_results(repository, EnvSecretResolver()):
                passed = passed and result.status != "failed"
                typer.echo(f"  {marks[result.status]}  {result.step:<15} {result.detail}".rstrip())
                if result.fix:
                    typer.echo(f"           fix: {result.fix}")
        return passed

    if not asyncio.run(check()):
        raise typer.Exit(1)


@app.command()
def resolve(
    run_file: Path, config: ConfigOption, model: ModelsOption = None, branch: BranchOption = None
) -> None:
    snapshot = _snapshot(run_file, config, model, branch)
    typer.echo(snapshot.model_dump_json(by_alias=True, indent=2))


@app.command()
def run(
    run_file: Path,
    config: ConfigOption,
    model: ModelsOption = None,
    branch: BranchOption = None,
    address: AddressOption = "localhost:7233",
    namespace: NamespaceOption = "default",
    attach: AttachOption = None,
    events: EventsOption = DEFAULT_EVENTS,
) -> None:
    snapshot = _snapshot(run_file, config, model, branch)
    stored = _attach(events, snapshot.uid, attach)
    if stored:
        snapshot = snapshot.model_copy(update={"attachments": stored})

    async def start() -> None:
        try:
            handle = await start_run(await connect(address, namespace), snapshot)
        except (ContinuationError, BranchError) as error:
            _attachments(events).discard(snapshot.uid)
            raise typer.BadParameter(str(error)) from error
        typer.echo(handle.id)

    asyncio.run(start())


@app.command()
def status(
    workflow_id: str,
    address: AddressOption = "localhost:7233",
    namespace: NamespaceOption = "default",
) -> None:
    async def query() -> None:
        client = await connect(address, namespace)
        result = await client.get_workflow_handle(workflow_id).query(AgentRunWorkflow.status)
        typer.echo(result.model_dump_json(by_alias=True, indent=2))

    asyncio.run(query())


@app.command()
def decide(
    workflow_id: str,
    decision_id: str,
    approve: Annotated[bool, typer.Option("--approve/--reject")],
    comment: str = "",
    model: Annotated[
        str | None, typer.Option(help="Retry a failed step with this permitted AgentModel")
    ] = None,
    address: AddressOption = "localhost:7233",
    namespace: NamespaceOption = "default",
) -> None:
    async def signal() -> None:
        client = await connect(address, namespace)
        await client.get_workflow_handle(workflow_id).signal(
            AgentRunWorkflow.decide,
            Decision(id=decision_id, approved=approve, comment=comment, model=model),
        )

    asyncio.run(signal())


@app.command()
def guide(
    workflow_id: str,
    text: str,
    interrupt: Annotated[bool, typer.Option(help="Restart the running step now")] = False,
    address: AddressOption = "localhost:7233",
    namespace: NamespaceOption = "default",
    attach: AttachOption = None,
    events: EventsOption = DEFAULT_EVENTS,
) -> None:
    stored = _attach(events, workflow_id.rsplit("/", 1)[-1], attach)

    async def signal() -> None:
        client = await connect(address, namespace)
        await client.get_workflow_handle(workflow_id).signal(
            AgentRunWorkflow.guide, Guidance(text=text, interrupt=interrupt, attachments=stored)
        )

    asyncio.run(signal())


@app.command()
def stop(
    workflow_id: str,
    address: AddressOption = "localhost:7233",
    namespace: NamespaceOption = "default",
) -> None:
    async def signal() -> None:
        client = await connect(address, namespace)
        await client.get_workflow_handle(workflow_id).signal(AgentRunWorkflow.stop, StopRequest())

    asyncio.run(signal())


@app.command()
def worker(
    workspaces: Annotated[Path, typer.Option()] = Path(".epochvane/workspaces"),
    events: EventsOption = DEFAULT_EVENTS,
    sandbox: SandboxKind = SandboxKind.LOCAL,
    image: str = "epochvane/capsule:dev",
    sandbox_network: Annotated[str, typer.Option(envvar="EPOCHVANE_SANDBOX_NETWORK")] = "bridge",
    sandbox_cpus: Annotated[str, typer.Option(envvar="EPOCHVANE_SANDBOX_CPUS")] = DockerLimits.cpus,
    sandbox_memory: Annotated[
        str, typer.Option(envvar="EPOCHVANE_SANDBOX_MEMORY")
    ] = DockerLimits.memory,
    model_proxy_listen: Annotated[
        str, typer.Option(envvar="EPOCHVANE_MODEL_PROXY_LISTEN")
    ] = "127.0.0.1:8788",
    model_proxy_url: Annotated[str | None, typer.Option(envvar="EPOCHVANE_MODEL_PROXY_URL")] = None,
    allow_bridge_network: Annotated[
        bool, typer.Option(envvar="EPOCHVANE_ALLOW_BRIDGE_NETWORK")
    ] = False,
    sandbox_https_proxy: Annotated[
        str | None,
        typer.Option(
            envvar="EPOCHVANE_SANDBOX_HTTPS_PROXY",
            help="HTTPS proxy for runtimes that reach their model directly, such as Claude Code",
        ),
    ] = None,
    address: AddressOption = "localhost:7233",
    namespace: NamespaceOption = "default",
) -> None:
    proxy_host, proxy_port = _listen_address(model_proxy_listen)
    if sandbox is SandboxKind.DOCKER:
        _check_sandbox_network(sandbox_network, allow_bridge_network)
    if model_proxy_url is None and sandbox is SandboxKind.DOCKER:
        raise typer.BadParameter(
            "set --model-proxy-url to an address sandboxes can reach, such as the sandbox "
            "network's gateway, and bind --model-proxy-listen to it",
            param_hint="--model-proxy-url",
        )
    proxy = ModelProxy(EnvSecretResolver(), model_proxy_url or f"http://{model_proxy_listen}")
    limits = DockerLimits(cpus=sandbox_cpus, memory=sandbox_memory)
    activities = RunActivities(
        runtimes={
            "scripted": ScriptedRuntime(),
            "opencode": OpenCodeRuntime(),
            "claude-code": ClaudeCodeRuntime(https_proxy=sandbox_https_proxy),
        },
        sandboxes=_sandboxes(sandbox, image, sandbox_network, limits),
        workspaces=workspaces.resolve(),
        events=JsonlEventStore(events.resolve(), redactor=environment_redactor()),
        gateway=proxy,
        attachments=_attachments(events),
    )

    async def serve() -> None:
        engine = build_worker(await connect(address, namespace), activities)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(proxy.serve(proxy_host, proxy_port))
            tasks.create_task(engine.run())

    asyncio.run(serve())


@app.command()
def serve(
    config: ConfigOption,
    events: EventsOption = DEFAULT_EVENTS,
    host: str = "127.0.0.1",
    port: int = 8787,
    address: AddressOption = "localhost:7233",
    namespace: NamespaceOption = "default",
) -> None:
    async def main() -> None:
        api = create_app(
            await connect(address, namespace),
            YamlConfigurationProvider(*config),
            JsonlEventStore(events.resolve()),
            attachments=_attachments(events),
        )
        await uvicorn.Server(uvicorn.Config(api, host=host, port=port)).serve()

    asyncio.run(main())


@app.command()
def logs(
    uid: str,
    follow: Annotated[bool, typer.Option("--follow", "-f")] = False,
    events: EventsOption = DEFAULT_EVENTS,
) -> None:
    store = JsonlEventStore(events.resolve())

    def show(event) -> None:
        who = "/".join(filter(None, (event.role, event.step)))
        typer.echo(f"{event.at:%H:%M:%S} {event.kind:<18} {who:<20} {event.message}")

    if not follow:
        for event in store.read(uid):
            show(event)
        return

    async def tail() -> None:
        async for event in store.follow(uid):
            show(event)

    asyncio.run(tail())


def _attachments(events: Path) -> AttachmentStore:
    return AttachmentStore(events.resolve() / "attachments")


def _attach(events: Path, run: str, files: list[Path] | None) -> tuple[Attachment, ...]:
    if not files:
        return ()
    mimetypes.add_type("image/webp", ".webp")
    uploads = [
        AttachmentUpload(
            name=path.name,
            mime_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            data=base64.b64encode(path.read_bytes()).decode(),
        )
        for path in files
    ]
    try:
        return _attachments(events).save(run, uploads)
    except AttachmentError as error:
        raise typer.BadParameter(str(error), param_hint="--attach") from error


def _listen_address(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if not host or not port.isdigit():
        raise typer.BadParameter(
            f"expected HOST:PORT, got {value}", param_hint="--model-proxy-listen"
        )
    return host.strip("[]"), int(port)


def _check_sandbox_network(network: str, allow_bridge: bool) -> None:
    hint = "see 'Sandbox network' in the README for hardened setups"
    if network == "host":
        raise typer.BadParameter(f"sandboxes must not share the host network; {hint}")
    if network == "bridge" and not allow_bridge:
        raise typer.BadParameter(
            "the default 'bridge' network lets sandboxes reach the host's LAN and services; "
            f"use a dedicated --sandbox-network ({hint}) or pass --allow-bridge-network",
            param_hint="--sandbox-network",
        )
    if not docker_network_exists(network):
        raise typer.BadParameter(
            f"docker network {network!r} does not exist", param_hint="--sandbox-network"
        )


def _sandboxes(
    kind: SandboxKind, image: str, network: str, limits: DockerLimits
) -> SandboxProvider:
    if kind is SandboxKind.DOCKER:
        return DockerSandboxProvider(image, network, limits)
    return LocalSandboxProvider()


def _snapshot(
    run_file: Path,
    config: list[Path],
    models: list[str] | None = None,
    branch: str | None = None,
) -> RunSnapshot:
    runs = YamlConfigurationProvider(run_file).load().all(AgentRun)
    if len(runs) != 1:
        raise typer.BadParameter(f"expected one AgentRun in {run_file}, found {len(runs)}")
    agent_run = _with_uid(runs[0])
    if branch is not None:
        try:
            spec = AgentRunSpec.model_validate({**dict(agent_run.spec), "branch": branch})
        except ValidationError as error:
            raise typer.BadParameter(f"{branch!r} is not a valid branch name") from error
        agent_run = agent_run.model_copy(update={"spec": spec})
    chosen = {}
    for item in models or []:
        role, sep, name = item.partition("=")
        if not sep or not role or not name:
            raise typer.BadParameter(f"--model expects role=AgentModel, got {item!r}")
        chosen[role] = name
    resolver = RunResolver(YamlConfigurationProvider(*config).load())
    try:
        return resolver.resolve(agent_run, chosen)
    except ResolutionError as error:
        raise typer.BadParameter(str(error)) from error


def _with_uid(agent_run: AgentRun) -> AgentRun:
    if agent_run.metadata.uid:
        return agent_run
    metadata = agent_run.metadata.model_copy(update={"uid": str(uuid.uuid4())})
    return agent_run.model_copy(update={"metadata": metadata})


SECRET_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD")


def environment_redactor(environ: dict[str, str] | None = None) -> Redactor:
    source = os.environ if environ is None else environ
    secrets = [value for name, value in source.items() if name.endswith(SECRET_SUFFIXES)]
    return Redactor().with_secrets(*secrets)

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import Field
from temporalio.client import (
    Client,
    WorkflowExecution,
    WorkflowExecutionStatus,
    WorkflowQueryFailedError,
)
from temporalio.service import RPCError

from epochvane.config import ConfigurationProvider, ResourceNotFound
from epochvane.events import JsonlEventStore, RunEvent
from epochvane.orchestration import (
    AgentRunWorkflow,
    ContinuationError,
    Decision,
    Guidance,
    ParentStillRunning,
    RunStatus,
    StopRequest,
    start_run,
)
from epochvane.resolution import ResolutionError, RunResolver, permitted_models
from epochvane.resources import AgentModel, AgentProfile, AgentProject, AgentRun, RunUid
from epochvane.resources.base import Model


class RunRequest(Model):
    project: str
    objective: str = Field(min_length=1)
    name: str | None = None
    profile: str | None = None
    models: dict[str, str] = {}
    """A permitted model per role, by AgentModel name, instead of the profile's own."""
    continues: RunUid | None = None
    """The uid of a finished run whose branch and work this run builds on."""
    namespace: str = "epochvane"


class RunSummary(Model):
    namespace: str
    uid: str
    name: str
    project: str
    execution: str
    status: RunStatus | None = None
    continues: str | None = None


class DecisionRequest(Model):
    approved: bool
    comment: str = ""
    model: str | None = None


class MessageRequest(Model):
    text: str = Field(min_length=1)
    interrupt: bool = False
    client_message_id: str | None = None


class ProjectSummary(Model):
    name: str
    repository: str
    profile: str


class ModelChoice(Model):
    name: str
    model: str
    """As the provider names it."""


class ProfileSummary(Model):
    name: str
    roles: dict[str, str]
    """Each role's model, as the provider names it."""
    choices: dict[str, list[ModelChoice]] = {}
    """Each role's permitted models, its own first."""


def create_app(
    client: Client,
    config: ConfigurationProvider,
    events: JsonlEventStore,
    task_queue: str | None = None,
) -> FastAPI:
    app = FastAPI(title="Epochvane")

    @app.get("/projects")
    async def projects() -> list[ProjectSummary]:
        found = sorted(config.load().all(AgentProject), key=lambda p: p.metadata.name)
        return [
            ProjectSummary(
                name=p.metadata.name,
                repository=p.spec.repository.url,
                profile=p.spec.default_profile_ref.name,
            )
            for p in found
        ]

    @app.get("/profiles")
    async def profiles(namespace: str = "epochvane") -> list[ProfileSummary]:
        store = config.load()
        found = [p for p in store.all(AgentProfile) if p.metadata.namespace == namespace]

        def model(name: str) -> str:
            try:
                return store.get(AgentModel, name, namespace).spec.model
            except ResourceNotFound:
                return name

        return [
            ProfileSummary(
                name=p.metadata.name,
                roles={role: model(b.model_ref.name) for role, b in p.spec.roles.items()},
                choices={
                    role: [
                        ModelChoice(name=name, model=model(name))
                        for name in permitted_models(binding, p.spec)
                    ]
                    for role, binding in p.spec.roles.items()
                },
            )
            for p in sorted(found, key=lambda p: p.metadata.name)
        ]

    @app.post("/runs", status_code=201)
    async def create(request: RunRequest) -> RunSummary:
        uid = str(uuid.uuid4())
        name = request.name or f"run-{uid[:8]}"
        run = AgentRun(
            metadata={"name": name, "namespace": request.namespace, "uid": uid},
            spec={
                "projectRef": request.project,
                "profileRef": request.profile,
                "objective": request.objective,
                "continues": request.continues,
            },
        )
        try:
            snapshot = RunResolver(config.load()).resolve(run, request.models)
        except ResolutionError as error:
            raise HTTPException(422, str(error)) from error
        kwargs = {"task_queue": task_queue} if task_queue else {}
        try:
            await start_run(client, snapshot, **kwargs)
        except ParentStillRunning as error:
            raise HTTPException(409, str(error)) from error
        except ContinuationError as error:
            raise HTTPException(422, str(error)) from error
        except RPCError as error:
            raise HTTPException(503, f"the workflow service is unavailable: {error}") from error
        return RunSummary(
            namespace=request.namespace,
            uid=uid,
            name=name,
            project=request.project,
            execution="RUNNING",
            continues=request.continues,
        )

    @app.get("/runs")
    async def runs(limit: int = 25) -> list[RunSummary]:
        summaries = []
        query = "WorkflowType='AgentRunWorkflow'"
        async for execution in client.list_workflows(query, limit=limit):
            summaries.append(await _summary(execution))
        return summaries

    @app.get("/runs/{namespace}/{uid}")
    async def run(namespace: str, uid: str) -> RunStatus:
        status = await _status(_workflow_id(namespace, uid))
        if status is None:
            raise HTTPException(404, "run not found")
        return status

    @app.post("/runs/{namespace}/{uid}/decisions/{decision_id}", status_code=202)
    async def decide(namespace: str, uid: str, decision_id: str, body: DecisionRequest) -> None:
        handle = client.get_workflow_handle(_workflow_id(namespace, uid))
        if body.model is not None:
            status = await _status(handle.id)
            pending = status.pending_decision if status else None
            if pending and pending.id == decision_id and body.model not in pending.models:
                choices = ", ".join(pending.models) or "none"
                raise HTTPException(422, f"model {body.model} is not permitted; choose: {choices}")
        decision = Decision(
            id=decision_id, approved=body.approved, comment=body.comment, model=body.model
        )
        await handle.signal(AgentRunWorkflow.decide, decision)

    @app.post("/runs/{namespace}/{uid}/messages", status_code=202)
    async def message(namespace: str, uid: str, body: MessageRequest) -> None:
        handle = client.get_workflow_handle(_workflow_id(namespace, uid))
        guidance = Guidance(
            text=body.text, interrupt=body.interrupt, client_message_id=body.client_message_id
        )
        await _signal(handle.signal(AgentRunWorkflow.guide, guidance))

    @app.post("/runs/{namespace}/{uid}/stop", status_code=202)
    async def stop(namespace: str, uid: str) -> None:
        handle = client.get_workflow_handle(_workflow_id(namespace, uid))
        await _signal(handle.signal(AgentRunWorkflow.stop, StopRequest()))

    @app.get("/runs/{namespace}/{uid}/events")
    async def stream(
        namespace: str, uid: str, after: int = 0, follow: bool = True
    ) -> StreamingResponse:
        source = events.follow(uid, after) if follow else _iterate(events.read(uid, after))
        return StreamingResponse(_sse(source), media_type="text/event-stream")

    async def _status(workflow_id: str) -> RunStatus | None:
        try:
            return await client.get_workflow_handle(workflow_id).query(AgentRunWorkflow.status)
        except (RPCError, WorkflowQueryFailedError):
            return None

    async def _summary(execution: WorkflowExecution) -> RunSummary:
        _, namespace, uid = execution.id.split("/", 2)
        memo = await execution.memo()
        return RunSummary(
            namespace=namespace,
            uid=uid,
            name=memo.get("name", uid[:8]),
            project=memo.get("project", ""),
            execution=_execution(execution.status),
            status=await _status(execution.id),
            continues=memo.get("continues"),
        )

    return app


async def _signal(sent: Awaitable[None]) -> None:
    try:
        await sent
    except RPCError as error:
        raise HTTPException(409, "run is not active") from error


async def _iterate(items: list[RunEvent]) -> AsyncIterator[RunEvent]:
    for item in items:
        yield item


async def _sse(source: AsyncIterator[RunEvent], keepalive: float = 15.0) -> AsyncIterator[str]:
    events = aiter(source)
    pending: asyncio.Future[RunEvent] | None = None
    try:
        while True:
            pending = pending or asyncio.ensure_future(anext(events))
            done, _ = await asyncio.wait({pending}, timeout=keepalive)
            if not done:
                yield ": ping\n\n"
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                return
            pending = None
            data = event.model_dump_json(by_alias=True)
            yield f"id: {event.seq}\nevent: {event.kind}\ndata: {data}\n\n"
    finally:
        if pending is not None:
            pending.cancel()


def _workflow_id(namespace: str, uid: str) -> str:
    return f"epochvane/{namespace}/{uid}"


def _execution(status: WorkflowExecutionStatus | None) -> str:
    return status.name if status else "UNKNOWN"

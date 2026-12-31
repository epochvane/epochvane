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
    WorkflowFailureError,
    WorkflowQueryFailedError,
)
from temporalio.service import RPCError

from epochvane.agents import Route
from epochvane.attachments import Attachment, AttachmentError, AttachmentStore, AttachmentUpload
from epochvane.config import ConfigurationProvider, ResourceNotFound
from epochvane.events import JsonlEventStore, RunEvent
from epochvane.orchestration import (
    AgentRunWorkflow,
    AlreadyPublishing,
    BranchCheckFailed,
    BranchRefused,
    ContinuationError,
    Decision,
    Guidance,
    ParentStillRunning,
    Publication,
    PublishDenied,
    RequestRefused,
    RoutingFailed,
    RunNotFound,
    RunStatus,
    RunStillRunning,
    StopRequest,
    WorkspaceGone,
    change_request_status,
    publish_run,
    route_message,
    run_branch,
    start_run,
)
from epochvane.orchestration.activities import ROUTE_FALLBACK
from epochvane.resolution import ResolutionError, RunResolver, permitted_models
from epochvane.resources import (
    AgentModel,
    AgentProfile,
    AgentProject,
    AgentRun,
    BranchName,
    RunUid,
)
from epochvane.resources.base import Model
from epochvane.scm import ChangeRequest


class RunRequest(Model):
    project: str
    objective: str = Field(min_length=1)
    name: str | None = None
    profile: str | None = None
    models: dict[str, str] = {}
    """A permitted model per role, by AgentModel name, instead of the profile's own."""
    continues: RunUid | None = None
    """The uid of a finished run whose branch and work this run builds on."""
    branch: BranchName | None = None
    """The branch to publish to, instead of a generated one."""
    skip_planning: bool = False
    update_from_base: bool = False
    client_message_id: str | None = None
    namespace: str = "epochvane"
    attachments: tuple[AttachmentUpload, ...] = ()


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


class PublishRequest(Model):
    pull_request: bool = False


class RouteRequest(Model):
    namespace: str = "epochvane"
    run: RunUid
    message: str = Field(min_length=1)
    summary: str = ""
    plan: str = ""
    files: tuple[str, ...] = ()
    client_message_id: str | None = None
    attachments: tuple[AttachmentUpload, ...] = ()


class RouteReply(Route):
    error: str | None = None


class MessageRequest(Model):
    text: str = Field(min_length=1)
    interrupt: bool = False
    client_message_id: str | None = None
    attachments: tuple[AttachmentUpload, ...] = ()


class ProjectSummary(Model):
    name: str
    repository: str
    profile: str
    default_branch: str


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
    attachments: AttachmentStore | None = None,
) -> FastAPI:
    app = FastAPI(title="Epochvane")

    async def _store(run: str, uploads: tuple[AttachmentUpload, ...]) -> tuple[Attachment, ...]:
        if not uploads:
            return ()
        if attachments is None:
            raise HTTPException(422, "This server is not set up to store images.")
        try:
            return await asyncio.to_thread(attachments.save, run, uploads)
        except AttachmentError as error:
            raise HTTPException(422, str(error)) from error

    def _discard(run: str) -> None:
        if attachments is not None:
            attachments.discard(run)

    @app.get("/projects")
    async def projects() -> list[ProjectSummary]:
        found = sorted(config.load().all(AgentProject), key=lambda p: p.metadata.name)
        return [
            ProjectSummary(
                name=p.metadata.name,
                repository=p.spec.repository.url,
                profile=p.spec.default_profile_ref.name,
                default_branch=p.spec.repository.default_branch,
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
                "branch": request.branch,
                "skipPlanning": request.skip_planning,
                "updateFromBase": request.update_from_base,
                "clientMessageId": request.client_message_id,
            },
        )
        try:
            snapshot = RunResolver(config.load()).resolve(run, request.models)
        except ResolutionError as error:
            raise HTTPException(422, str(error)) from error
        stored = await _store(uid, request.attachments)
        if stored:
            snapshot = snapshot.model_copy(update={"attachments": stored})
        kwargs = {"task_queue": task_queue} if task_queue else {}
        try:
            await start_run(client, snapshot, **kwargs)
        except ParentStillRunning as error:
            _discard(uid)
            raise HTTPException(409, str(error)) from error
        except ContinuationError as error:
            _discard(uid)
            raise HTTPException(422, str(error)) from error
        except BranchRefused as error:
            _discard(uid)
            raise HTTPException(422, str(error)) from error
        except BranchCheckFailed as error:
            _discard(uid)
            raise HTTPException(502, str(error)) from error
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
        query = "WorkflowType='AgentRunWorkflow'"
        executions = [execution async for execution in client.list_workflows(query, limit=limit)]
        return list(await asyncio.gather(*(_summary(execution) for execution in executions)))

    @app.get("/runs/{namespace}/{uid}")
    async def run(namespace: str, uid: str) -> RunStatus:
        status = await _status(_workflow_id(namespace, uid))
        if status is None:
            raise HTTPException(404, "run not found")
        return status

    @app.post("/runs/{namespace}/{uid}/publish")
    async def publish(namespace: str, uid: str, body: PublishRequest) -> Publication:
        kwargs = {"task_queue": task_queue} if task_queue else {}
        try:
            return await publish_run(client, namespace, uid, body.pull_request, **kwargs)
        except RequestRefused as error:
            raise _refusal(error) from error
        except RPCError as error:
            raise HTTPException(503, f"the workflow service is unavailable: {error}") from error

    @app.get("/runs/{namespace}/{uid}/change-request")
    async def change_request(namespace: str, uid: str) -> ChangeRequest | None:
        kwargs = {"task_queue": task_queue} if task_queue else {}
        try:
            project, branch = await run_branch(client, namespace, uid)
            repository = config.load().get(AgentProject, project, namespace).spec.repository
            if not branch:
                return None
            return await change_request_status(client, namespace, uid, repository, branch, **kwargs)
        except ResourceNotFound as error:
            raise HTTPException(404, f"project {project!r} is no longer configured") from error
        except RequestRefused as error:
            raise _refusal(error) from error
        except RPCError as error:
            raise HTTPException(503, f"the workflow service is unavailable: {error}") from error

    @app.post("/chats/route")
    async def route(body: RouteRequest) -> RouteReply:
        stored = await _store(body.run, body.attachments)
        kwargs = {"task_queue": task_queue} if task_queue else {}
        try:
            route = await route_message(
                client,
                body.namespace,
                body.run,
                body.message,
                summary=body.summary,
                plan=body.plan,
                files=body.files,
                client_message_id=body.client_message_id,
                attachments=stored,
                **kwargs,
            )
        except (RoutingFailed, WorkspaceGone) as error:
            return RouteReply(kind="work", reply=ROUTE_FALLBACK, error=str(error))
        except RequestRefused as error:
            raise _refusal(error) from error
        except RPCError as error:
            raise HTTPException(503, f"the workflow service is unavailable: {error}") from error
        return RouteReply(**dict(route))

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
        stored = await _store(uid, body.attachments)
        handle = client.get_workflow_handle(_workflow_id(namespace, uid))
        guidance = Guidance(
            text=body.text,
            interrupt=body.interrupt,
            client_message_id=body.client_message_id,
            attachments=stored,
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

    async def _status(workflow_id: str, timeout: float = 5) -> RunStatus | None:
        try:
            query = client.get_workflow_handle(workflow_id).query(AgentRunWorkflow.status)
            return await asyncio.wait_for(query, timeout)
        except (RPCError, WorkflowQueryFailedError, TimeoutError):
            return None

    async def _finished_status(execution: WorkflowExecution) -> RunStatus | None:
        # The workflow returns normally for Completed, Failed, Rejected and
        # Stopped, so its stored result carries the phase. Reading it needs
        # no worker polling; only a failed/terminated execution has no result,
        # and then a query is tried briefly before giving up.
        handle = client.get_workflow_handle_for(
            AgentRunWorkflow.run, execution.id, run_id=execution.run_id
        )
        try:
            return await asyncio.wait_for(handle.result(follow_runs=False), timeout=5)
        except WorkflowFailureError:
            return await _status(execution.id, timeout=2)
        except (RPCError, TimeoutError):
            return None

    async def _summary(execution: WorkflowExecution) -> RunSummary:
        _, namespace, uid = execution.id.split("/", 2)
        memo = await execution.memo()
        status = (
            await _status(execution.id, timeout=2)
            if execution.status
            in (WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.CONTINUED_AS_NEW)
            else await _finished_status(execution)
        )
        return RunSummary(
            namespace=namespace,
            uid=uid,
            name=memo.get("name", uid[:8]),
            project=memo.get("project", ""),
            execution=_execution(execution.status),
            status=status,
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


def _refusal(error: RequestRefused) -> HTTPException:
    if isinstance(error, RunNotFound):
        status = 404
    elif isinstance(error, (RunStillRunning, WorkspaceGone, AlreadyPublishing)):
        status = 409
    elif isinstance(error, PublishDenied):
        status = 422
    else:
        status = 502
    return HTTPException(status, str(error))


def _workflow_id(namespace: str, uid: str) -> str:
    return f"epochvane/{namespace}/{uid}"


def _execution(status: WorkflowExecutionStatus | None) -> str:
    return status.name if status else "UNKNOWN"

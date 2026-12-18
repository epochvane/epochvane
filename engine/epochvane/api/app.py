import uuid
from collections.abc import AsyncIterator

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

from epochvane.config import ConfigurationProvider
from epochvane.events import JsonlEventStore, RunEvent
from epochvane.orchestration import AgentRunWorkflow, Decision, RunStatus, start_run
from epochvane.resolution import ResolutionError, RunResolver
from epochvane.resources import AgentProject, AgentRun
from epochvane.resources.base import Model


class RunRequest(Model):
    project: str
    objective: str = Field(min_length=1)
    name: str | None = None
    profile: str | None = None
    namespace: str = "epochvane"


class RunSummary(Model):
    namespace: str
    uid: str
    name: str
    project: str
    execution: str
    status: RunStatus | None = None


class DecisionRequest(Model):
    approved: bool
    comment: str = ""


def create_app(
    client: Client,
    config: ConfigurationProvider,
    events: JsonlEventStore,
    task_queue: str | None = None,
) -> FastAPI:
    app = FastAPI(title="Epochvane")

    @app.get("/projects")
    async def projects() -> list[str]:
        return sorted(p.metadata.name for p in config.load().all(AgentProject))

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
            },
        )
        try:
            snapshot = RunResolver(config.load()).resolve(run)
        except ResolutionError as error:
            raise HTTPException(422, str(error)) from error
        kwargs = {"task_queue": task_queue} if task_queue else {}
        await start_run(client, snapshot, **kwargs)
        return RunSummary(
            namespace=request.namespace,
            uid=uid,
            name=name,
            project=request.project,
            execution="RUNNING",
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
        decision = Decision(id=decision_id, approved=body.approved, comment=body.comment)
        await handle.signal(AgentRunWorkflow.decide, decision)

    @app.get("/runs/{namespace}/{uid}/events")
    async def stream(namespace: str, uid: str, after: int = 0) -> StreamingResponse:
        return StreamingResponse(_sse(events.follow(uid, after)), media_type="text/event-stream")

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
        )

    return app


async def _sse(source: AsyncIterator[RunEvent]) -> AsyncIterator[str]:
    async for event in source:
        data = event.model_dump_json(by_alias=True)
        yield f"id: {event.seq}\nevent: {event.kind}\ndata: {data}\n\n"


def _workflow_id(namespace: str, uid: str) -> str:
    return f"epochvane/{namespace}/{uid}"


def _execution(status: WorkflowExecutionStatus | None) -> str:
    return status.name if status else "UNKNOWN"

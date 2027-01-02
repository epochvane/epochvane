import uuid
from datetime import timedelta

from temporalio.client import (
    Client,
    WorkflowExecution,
    WorkflowExecutionDescription,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowQueryFailedError,
)
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.service import RPCError, RPCStatusCode

from epochvane.resolution import ChangeSummary, Continuation, RunSnapshot

from .branches import BranchCheckWorkflow
from .contract import BranchCheck, Guidance, RouteInput
from .workflow import AgentRunWorkflow

TASK_QUEUE = "epochvane-engine"


class ContinuationError(ValueError):
    pass


class ParentStillRunning(ContinuationError):
    pass


class ParentNotFound(ContinuationError):
    pass


class BranchError(ValueError):
    pass


class BranchRefused(BranchError):
    pass


class BranchCheckFailed(BranchError):
    pass


async def connect(address: str, namespace: str = "default") -> Client:
    return await Client.connect(
        address, namespace=namespace, data_converter=pydantic_data_converter
    )


async def start_run(
    client: Client, snapshot: RunSnapshot, task_queue: str = TASK_QUEUE
) -> WorkflowHandle:
    if snapshot.run.continues is not None:
        snapshot = await _with_parent(client, snapshot)
    elif snapshot.run.branch is not None:
        await _check_branch(client, snapshot, task_queue)
    continuation = snapshot.continuation
    memo = {
        "name": snapshot.run_name,
        "project": snapshot.project_name,
        "branch": continuation.branch if continuation else snapshot.branch,
        "base": continuation.base if continuation else "",
    }
    if snapshot.run.continues:
        memo["continues"] = snapshot.run.continues
    if snapshot.publishes_checkpoints:
        memo["keepsCheckpoints"] = True
    return await client.start_workflow(
        AgentRunWorkflow.run,
        snapshot,
        id=snapshot.workflow_id,
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        memo=memo,
    )


async def _check_branch(client: Client, snapshot: RunSnapshot, task_queue: str) -> None:
    check = BranchCheck(repository=snapshot.project.repository, branch=snapshot.branch)
    try:
        verdict = await client.execute_workflow(
            BranchCheckWorkflow.run,
            check,
            id=f"epochvane-branch/{snapshot.namespace}/{snapshot.uid}/{uuid.uuid4()}",
            task_queue=task_queue,
            execution_timeout=timedelta(minutes=5),
        )
    except WorkflowFailureError as error:
        cause: BaseException = error
        while (inner := getattr(cause, "cause", None)) is not None:
            cause = inner
        reason = getattr(cause, "message", None) or str(cause)
        raise BranchCheckFailed(f"could not check branch {snapshot.branch}: {reason}") from error
    if verdict.refusal:
        raise BranchRefused(verdict.refusal)


async def _with_parent(client: Client, snapshot: RunSnapshot) -> RunSnapshot:
    parent_uid = snapshot.run.continues
    assert parent_uid is not None
    parent_id = f"epochvane/{snapshot.namespace}/{parent_uid}"
    try:
        description = await client.get_workflow_handle(parent_id).describe()
    except RPCError as error:
        if error.status is not RPCStatusCode.NOT_FOUND:
            raise
        raise ParentNotFound(
            f"cannot continue {parent_uid}: no run with that id exists "
            f"in namespace {snapshot.namespace!r}"
        ) from error
    if description.status in (
        WorkflowExecutionStatus.RUNNING,
        WorkflowExecutionStatus.CONTINUED_AS_NEW,
    ):
        raise ParentStillRunning(
            f"run {parent_uid} is still running; wait for it to finish before continuing it"
        )
    memo = await description.memo() or {}
    if (project := memo.get("project")) and project != snapshot.project_name:
        raise ContinuationError(
            f"run {parent_uid} belongs to project {project!r}, not {snapshot.project_name!r}; "
            "a run can only continue one from the same project"
        )
    existing = snapshot.continuation
    branch = memo.get("branch") or (existing.branch if existing else "")
    if not isinstance(branch, str) or not branch:
        raise ContinuationError(
            f"cannot continue {parent_uid}: it predates run continuations and has no recorded "
            "branch; start a fresh run from its published branch instead"
        )
    base = await _parent_base(client, description, parent_uid)
    return snapshot.model_copy(
        update={
            "continuation": Continuation(
                parent_uid=parent_uid,
                branch=branch,
                base=base,
                keeps_checkpoints=memo.get("keepsCheckpoints") is True,
                has_images=await _parent_has_images(
                    client, description, snapshot, parent_uid, existing
                ),
                change=await _parent_change(client, description),
            )
        }
    )


async def _parent_base(
    client: Client, description: WorkflowExecutionDescription, parent_uid: str
) -> str:
    if base := await _parent_base_commit(client, description):
        return base
    raise ContinuationError(
        f"cannot continue {parent_uid}: the run's base commit is unknown; start a fresh run "
        "from its published branch instead"
    )


async def _parent_has_images(
    client: Client,
    description: WorkflowExecutionDescription,
    snapshot: RunSnapshot,
    parent_uid: str,
    existing: Continuation | None,
) -> bool:
    if existing is not None and existing.has_images:
        return True
    try:
        if await _run_history_has_images(client, description):
            return True
        return await _routed_history_has_images(client, snapshot.namespace, parent_uid)
    except Exception:
        return True


async def _run_history_has_images(
    client: Client, description: WorkflowExecutionDescription
) -> bool:
    async for event in client.get_workflow_handle(description.id).fetch_history_events(
        page_size=1000
    ):
        kind = event.WhichOneof("attributes")
        if kind == "workflow_execution_started_event_attributes":
            decoded = await client.data_converter.decode(
                event.workflow_execution_started_event_attributes.input.payloads,
                [RunSnapshot],
            )
            if decoded and (
                decoded[0].attachments
                or (decoded[0].continuation is not None and decoded[0].continuation.has_images)
            ):
                return True
        elif kind == "workflow_execution_signaled_event_attributes":
            signaled = event.workflow_execution_signaled_event_attributes
            if signaled.signal_name != "guide":
                continue
            decoded = await client.data_converter.decode(signaled.input.payloads, [Guidance])
            if decoded and decoded[0].attachments:
                return True
    return False


async def _routed_history_has_images(client: Client, namespace: str, parent_uid: str) -> bool:
    prefix = f"epochvane-route/{namespace}/{parent_uid}/"
    try:
        return await _scan_route_executions(
            client, f"WorkflowId STARTS_WITH '{prefix}' AND WorkflowType='RouteWorkflow'", prefix
        )
    except Exception:
        return await _scan_route_executions(client, "WorkflowType='RouteWorkflow'", prefix)


async def _scan_route_executions(client: Client, query: str, prefix: str) -> bool:
    async for execution in client.list_workflows(query):
        if not execution.id.startswith(prefix):
            continue
        if await _route_history_has_images(client, execution):
            return True
    return False


async def _route_history_has_images(client: Client, execution: WorkflowExecution) -> bool:
    handle = client.get_workflow_handle(execution.id, run_id=execution.run_id)
    async for event in handle.fetch_history_events(page_size=1):
        if event.WhichOneof("attributes") != "workflow_execution_started_event_attributes":
            return False
        decoded = await client.data_converter.decode(
            event.workflow_execution_started_event_attributes.input.payloads, [RouteInput]
        )
        return bool(decoded and decoded[0].attachments)
    return False


async def _parent_base_commit(
    client: Client, description: WorkflowExecutionDescription
) -> str | None:
    handle = client.get_workflow_handle(description.id)
    try:
        result = await handle.result()
    except Exception:
        result = None
    if result is not None:
        workspace = (
            result.get("workspace")
            if isinstance(result, dict)
            else getattr(result, "workspace", None)
        )
        base = (
            workspace.get("base")
            if isinstance(workspace, dict)
            else getattr(workspace, "base", None)
        )
        if isinstance(base, str) and base:
            return base
    memo = await description.memo() or {}
    if (base := memo.get("base")) and isinstance(base, str):
        return base
    try:
        status = await handle.query(AgentRunWorkflow.status)
    except (RPCError, WorkflowQueryFailedError):
        return None
    workspace = getattr(status, "workspace", None)
    base = getattr(workspace, "base", None) if workspace is not None else None
    return base if isinstance(base, str) and base else None


async def _parent_change(
    client: Client, description: WorkflowExecutionDescription
) -> ChangeSummary | None:
    handle = client.get_workflow_handle(description.id)
    try:
        result = await handle.result()
    except Exception:
        return None
    change = result.get("change") if isinstance(result, dict) else getattr(result, "change", None)
    if change is None:
        return None
    if isinstance(change, ChangeSummary):
        return change
    return ChangeSummary.model_validate(change)

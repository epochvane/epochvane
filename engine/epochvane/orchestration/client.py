import uuid
from datetime import timedelta

from temporalio.client import (
    Client,
    WorkflowExecutionDescription,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowQueryFailedError,
)
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.service import RPCError, RPCStatusCode

from epochvane.resolution import Continuation, RunSnapshot

from .branches import BranchCheckWorkflow
from .contract import BranchCheck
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

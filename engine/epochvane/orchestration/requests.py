import uuid
from datetime import timedelta

from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowQueryFailedError,
)
from temporalio.exceptions import ApplicationError, WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from epochvane.agents import Route
from epochvane.attachments import Attachment
from epochvane.resolution import ChangeSummary, RunSnapshot
from epochvane.resources.project import Repository
from epochvane.scm import ChangeRequest, Workspace

from .activities import WORKSPACE_GONE
from .branches import ChangeRequestWorkflow
from .chat import PublishWorkflow, RouteWorkflow
from .client import TASK_QUEUE
from .contract import BranchCheck, Publication, PublishInput, RouteInput
from .workflow import AgentRunWorkflow


class RequestRefused(ValueError):
    pass


class RunNotFound(RequestRefused):
    pass


class RunStillRunning(RequestRefused):
    pass


class WorkspaceGone(RequestRefused):
    pass


class PublishDenied(RequestRefused):
    pass


class AlreadyPublishing(RequestRefused):
    pass


class PublishFailed(RequestRefused):
    pass


class RoutingFailed(RequestRefused):
    pass


class LookupFailed(RequestRefused):
    pass


async def finished_run(
    client: Client, namespace: str, uid: str
) -> tuple[RunSnapshot, Workspace, ChangeSummary | None]:
    handle = client.get_workflow_handle_for(AgentRunWorkflow.run, f"epochvane/{namespace}/{uid}")
    try:
        description = await handle.describe()
    except RPCError as error:
        if error.status is RPCStatusCode.NOT_FOUND:
            raise RunNotFound(f"run {uid} does not exist in namespace {namespace!r}") from error
        raise
    if description.status in (
        WorkflowExecutionStatus.RUNNING,
        WorkflowExecutionStatus.CONTINUED_AS_NEW,
    ):
        raise RunStillRunning(
            f"run {uid} is still running; wait for it to finish before publishing it"
        )
    try:
        status = await handle.result()
    except WorkflowFailureError:
        try:
            status = await handle.query(AgentRunWorkflow.status)
        except (RPCError, WorkflowQueryFailedError) as error:
            raise WorkspaceGone(f"the workspace of run {uid} is no longer available") from error
    if status.workspace is None:
        raise WorkspaceGone(f"the workspace of run {uid} is no longer available")
    events = handle.fetch_history_events(page_size=1)
    try:
        event = await anext(events)
    except StopAsyncIteration as error:
        raise WorkspaceGone(f"the workspace of run {uid} is no longer available") from error
    decoded = await client.data_converter.decode(
        event.workflow_execution_started_event_attributes.input.payloads, [RunSnapshot]
    )
    return decoded[0], status.workspace, status.change


async def publish_run(
    client: Client, namespace: str, uid: str, pull_request: bool, task_queue: str = TASK_QUEUE
) -> Publication:
    snapshot, workspace, change = await finished_run(client, namespace, uid)
    if snapshot.approvals.push == "Denied":
        raise PublishDenied(
            f"run {uid} cannot be published: profile {snapshot.profile_name!r} denies pushing"
        )
    if pull_request and snapshot.approvals.pull_request == "Denied":
        raise PublishDenied(
            f"run {uid} cannot open a change request: profile {snapshot.profile_name!r} "
            "denies change requests"
        )
    try:
        return await client.execute_workflow(
            PublishWorkflow.run,
            PublishInput(
                snapshot=snapshot, workspace=workspace, pull_request=pull_request, change=change
            ),
            id=f"epochvane-publish/{namespace}/{uid}",
            task_queue=task_queue,
        )
    except WorkflowAlreadyStartedError as error:
        raise AlreadyPublishing(f"run {uid} is already being published") from error
    except WorkflowFailureError as error:
        _raise_publish_failure(error, uid)


async def route_message(
    client: Client,
    namespace: str,
    uid: str,
    message: str,
    summary: str = "",
    plan: str = "",
    files: tuple[str, ...] = (),
    client_message_id: str | None = None,
    attachments: tuple[Attachment, ...] = (),
    task_queue: str = TASK_QUEUE,
) -> Route:
    snapshot, workspace, _change = await finished_run(client, namespace, uid)
    request = RouteInput(
        snapshot=snapshot,
        workspace=workspace,
        message=message,
        summary=summary,
        plan=plan,
        files=files,
        client_message_id=client_message_id or str(uuid.uuid4()),
        attachments=attachments,
    )
    try:
        return await client.execute_workflow(
            RouteWorkflow.run,
            request,
            id=f"epochvane-route/{namespace}/{uid}/{uuid.uuid4()}",
            task_queue=task_queue,
        )
    except WorkflowFailureError as error:
        chain = _cause_chain(error)
        innermost = chain[-1] if chain else error
        message_text = getattr(innermost, "message", None) or str(innermost)
        raise RoutingFailed(message_text) from error


async def run_branch(client: Client, namespace: str, uid: str) -> tuple[str, str]:
    """The project a run belongs to and the branch it publishes to."""
    try:
        found = await client.get_workflow_handle(f"epochvane/{namespace}/{uid}").describe()
    except RPCError as error:
        if error.status is RPCStatusCode.NOT_FOUND:
            raise RunNotFound(f"run {uid} does not exist in namespace {namespace!r}") from error
        raise
    memo = await found.memo()
    return memo.get("project", ""), memo.get("branch", "")


async def change_request_status(
    client: Client,
    namespace: str,
    uid: str,
    repository: Repository,
    branch: str,
    task_queue: str = TASK_QUEUE,
) -> ChangeRequest | None:
    try:
        return await client.execute_workflow(
            ChangeRequestWorkflow.run,
            BranchCheck(repository=repository, branch=branch),
            id=f"epochvane-change-request/{namespace}/{uid}/{uuid.uuid4()}",
            task_queue=task_queue,
            execution_timeout=timedelta(minutes=1),
        )
    except WorkflowFailureError as error:
        innermost = (_cause_chain(error) or [error])[-1]
        raise LookupFailed(getattr(innermost, "message", None) or str(innermost)) from error


def _cause_chain(error: BaseException) -> list[BaseException]:
    chain = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = getattr(current, "cause", None)
    return chain


def _raise_publish_failure(error: WorkflowFailureError, uid: str) -> None:
    chain = _cause_chain(error)
    for cause in chain:
        if isinstance(cause, ApplicationError) and cause.type == WORKSPACE_GONE:
            message = getattr(cause, "message", None) or str(cause)
            if uid not in message:
                message = f"the workspace of run {uid} is no longer available"
            raise WorkspaceGone(message) from error
    innermost = chain[-1] if chain else error
    message = getattr(innermost, "message", None) or str(innermost)
    if uid not in message:
        message = f"publishing run {uid} failed: {message}"
    raise PublishFailed(message) from error

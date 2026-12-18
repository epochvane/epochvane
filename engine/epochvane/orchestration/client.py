from temporalio.client import Client, WorkflowHandle
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.contrib.pydantic import pydantic_data_converter

from epochvane.resolution import RunSnapshot

from .workflow import AgentRunWorkflow

TASK_QUEUE = "epochvane-engine"


async def connect(address: str, namespace: str = "default") -> Client:
    return await Client.connect(
        address, namespace=namespace, data_converter=pydantic_data_converter
    )


async def start_run(
    client: Client, snapshot: RunSnapshot, task_queue: str = TASK_QUEUE
) -> WorkflowHandle:
    return await client.start_workflow(
        AgentRunWorkflow.run,
        snapshot,
        id=snapshot.workflow_id,
        task_queue=task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        execution_timeout=snapshot.limits.max_run_duration,
        memo={"name": snapshot.run_name, "project": snapshot.project_name},
    )

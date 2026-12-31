from typing import Any

from temporalio.client import Client
from temporalio.worker import Worker
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner, SandboxRestrictions

from .activities import RunActivities
from .branches import BranchCheckWorkflow, ChangeRequestWorkflow
from .chat import PublishWorkflow, RouteWorkflow
from .client import TASK_QUEUE
from .workflow import AgentRunWorkflow

_RUNNER = SandboxedWorkflowRunner(
    restrictions=SandboxRestrictions.default.with_passthrough_modules("epochvane.models")
)


def build_worker(
    client: Client, activities: RunActivities, task_queue: str = TASK_QUEUE, **options: Any
) -> Worker:
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[
            AgentRunWorkflow,
            BranchCheckWorkflow,
            ChangeRequestWorkflow,
            PublishWorkflow,
            RouteWorkflow,
        ],
        workflow_runner=_RUNNER,
        activities=[
            activities.emit,
            activities.prepare_workspace,
            activities.continue_workspace,
            activities.check_branch,
            activities.change_request,
            activities.plan,
            activities.route,
            activities.route_fallback,
            activities.implement,
            activities.take_over,
            activities.validate,
            activities.task_base,
            activities.run_task_test,
            activities.check_task,
            activities.replan,
            activities.review,
            activities.finish,
            activities.publish,
            activities.publish_on_request,
            activities.merge_base,
            activities.commit_merge,
        ],
        **options,
    )

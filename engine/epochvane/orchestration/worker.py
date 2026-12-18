from temporalio.client import Client
from temporalio.worker import Worker

from .activities import RunActivities
from .client import TASK_QUEUE
from .workflow import AgentRunWorkflow


def build_worker(client: Client, activities: RunActivities, task_queue: str = TASK_QUEUE) -> Worker:
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[AgentRunWorkflow],
        activities=[
            activities.emit,
            activities.prepare_workspace,
            activities.plan,
            activities.implement,
            activities.validate,
            activities.review,
            activities.publish,
        ],
    )

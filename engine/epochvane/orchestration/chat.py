from contextlib import suppress
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from epochvane.agents import Route

    from .contract import Publication, PublishInput, RouteInput


@workflow.defn
class PublishWorkflow:
    @workflow.run
    async def run(self, request: PublishInput) -> Publication:
        return await workflow.execute_activity(
            "publish_on_request",
            request,
            result_type=Publication,
            schedule_to_close_timeout=timedelta(minutes=4),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn
class RouteWorkflow:
    @workflow.run
    async def run(self, request: RouteInput) -> Route:
        try:
            return await workflow.execute_activity(
                "route",
                request,
                result_type=Route,
                schedule_to_close_timeout=timedelta(minutes=4),
                heartbeat_timeout=timedelta(minutes=1),
                retry_policy=RetryPolicy(maximum_attempts=2),
            )
        except ActivityError:
            with suppress(ActivityError):
                await workflow.execute_activity(
                    "route_fallback",
                    request,
                    schedule_to_close_timeout=timedelta(minutes=1),
                    retry_policy=RetryPolicy(maximum_attempts=1),
                )
            raise

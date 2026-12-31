from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from epochvane.scm import ChangeRequest

    from .contract import BranchCheck, BranchVerdict


@workflow.defn
class BranchCheckWorkflow:
    @workflow.run
    async def run(self, check: BranchCheck) -> BranchVerdict:
        return await workflow.execute_activity(
            "check_branch",
            check,
            result_type=BranchVerdict,
            schedule_to_close_timeout=timedelta(minutes=4),
            retry_policy=RetryPolicy(maximum_attempts=2),
        )


@workflow.defn
class ChangeRequestWorkflow:
    @workflow.run
    async def run(self, query: BranchCheck) -> ChangeRequest | None:
        return await workflow.execute_activity(
            "change_request",
            query,
            result_type=ChangeRequest | None,
            schedule_to_close_timeout=timedelta(seconds=50),
            retry_policy=RetryPolicy(maximum_attempts=1),
        )

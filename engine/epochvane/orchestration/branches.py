from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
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

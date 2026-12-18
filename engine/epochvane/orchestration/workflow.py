from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from epochvane.agents import Plan, PlannedTask, Review, TaskResult, Validation, repair_task
    from epochvane.events import EventKind, RunEvent
    from epochvane.resolution import RunSnapshot
    from epochvane.resources.profile import Approval
    from epochvane.scm import Workspace

    from .contract import (
        Decision,
        PendingDecision,
        Phase,
        Publication,
        ReviewInput,
        RunStatus,
        StepInput,
        TaskInput,
    )

_RETRY = RetryPolicy(maximum_attempts=3)
_SHORT = timedelta(minutes=10)
_AGENT = timedelta(minutes=50)
_EMIT = timedelta(seconds=10)


@workflow.defn
class AgentRunWorkflow:
    def __init__(self) -> None:
        self._status: RunStatus | None = None
        self._decisions: dict[str, Decision] = {}
        self._run = ""

    @workflow.run
    async def run(self, snapshot: RunSnapshot) -> RunStatus:
        self._run = snapshot.uid
        self._update(snapshot_digest=snapshot.digest)
        await self._enter(Phase.PLANNING)
        workspace = await self._activity("prepare_workspace", snapshot, Workspace, _SHORT)
        self._update(workspace=workspace)
        step = StepInput(snapshot=snapshot, workspace=workspace)

        plan = await self._activity("plan", step, Plan, _AGENT)
        self._update(plan_revision=1, total_tasks=len(plan.tasks))
        if not await self._gate("plan", snapshot.approvals.plan, plan.describe()):
            return await self._enter(Phase.REJECTED)

        await self._enter(Phase.IMPLEMENTING)
        for task in plan.tasks:
            await self._implement(step, task)

        review = await self._review_until_approved(step, snapshot.limits.max_repair_rounds)
        if not review.approved:
            return await self._enter(Phase.FAILED)

        if snapshot.approvals.push == "Denied":
            return await self._enter(Phase.COMPLETED)
        if not await self._gate("publish", snapshot.approvals.push, review.summary):
            return await self._enter(Phase.REJECTED)

        await self._enter(Phase.PUBLISHING)
        publication = await self._activity("publish", step, Publication, _SHORT)
        self._update(publication=publication)
        await self._emit("publication", publication.url or publication.branch)
        return await self._enter(Phase.COMPLETED)

    @workflow.signal
    def decide(self, decision: Decision) -> None:
        self._decisions[decision.id] = decision

    @workflow.query
    def status(self) -> RunStatus:
        assert self._status is not None
        return self._status

    async def _review_until_approved(self, step: StepInput, max_repairs: int) -> Review:
        for attempt in range(max_repairs + 1):
            self._update(repair_round=attempt)
            await self._enter(Phase.REVIEWING)
            validation = await self._activity("validate", step, Validation, _SHORT)
            review = await self._review(step, validation)
            approved = review.approved and validation.passed
            review = review.model_copy(update={"approved": approved})
            self._update(review=review)
            if approved or attempt == max_repairs:
                return review
            await self._enter(Phase.IMPLEMENTING)
            await self._implement(step, repair_task(attempt + 1, review.issues, validation))
        raise AssertionError("unreachable")

    async def _review(self, step: StepInput, validation: Validation) -> Review:
        if "reviewer" not in step.snapshot.roles:
            return Review(approved=validation.passed, summary=validation.report)
        review_input = ReviewInput(**dict(step), validation=validation)
        return await self._activity("review", review_input, Review, _AGENT)

    async def _implement(self, step: StepInput, task: PlannedTask) -> None:
        task_input = TaskInput(**dict(step), task=task)
        result = await self._activity("implement", task_input, TaskResult, _AGENT)
        status = self.status()
        self._update(completed_tasks=status.completed_tasks + 1, results=(*status.results, result))

    async def _gate(self, subject: str, approval: Approval, summary: str) -> bool:
        if approval != "Required":
            return approval == "NotRequired"
        decision_id = f"{subject}-{self.status().plan_revision}"
        previous = self.status().phase
        self._update(pending_decision=PendingDecision(id=decision_id, summary=summary))
        await self._enter(Phase.AWAITING_DECISION)
        await self._emit("decision.requested", summary, decision_id)
        await workflow.wait_condition(lambda: decision_id in self._decisions)
        decision = self._decisions[decision_id]
        self._update(pending_decision=None)
        verdict = "approved" if decision.approved else "rejected"
        await self._emit("decision.answered", f"{verdict} {decision.comment}".strip(), decision_id)
        await self._enter(previous)
        return decision.approved

    async def _enter(self, phase: Phase) -> RunStatus:
        status = self._update(phase=phase)
        await self._emit("phase", phase.value)
        return status

    async def _emit(self, kind: EventKind, message: str, step: str | None = None) -> None:
        event = RunEvent(run=self._run, at=workflow.now(), kind=kind, message=message, step=step)
        await workflow.execute_local_activity(
            "emit", event, start_to_close_timeout=_EMIT, retry_policy=_RETRY
        )

    async def _activity[T](self, name: str, arg: object, result: type[T], timeout: timedelta) -> T:
        return await workflow.execute_activity(
            name, arg, result_type=result, start_to_close_timeout=timeout, retry_policy=_RETRY
        )

    def _update(self, **changes: object) -> RunStatus:
        if self._status is None:
            self._status = RunStatus(**changes)
        else:
            self._status = self._status.model_copy(update=changes)
        return self._status

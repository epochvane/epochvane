import asyncio
from contextlib import suppress
from datetime import timedelta
from enum import StrEnum
from functools import partial
from typing import Any

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError
from temporalio.workflow import ActivityCancellationType

with workflow.unsafe.imports_passed_through():
    from epochvane.agents import (
        Plan,
        PlannedTask,
        Review,
        TaskResult,
        Validation,
        feedback_task,
        repair_task,
    )
    from epochvane.events import EventKind, RunEvent
    from epochvane.resolution import RunSnapshot
    from epochvane.resources.profile import Approval
    from epochvane.scm import Workspace

    from .contract import (
        Decision,
        Guidance,
        PendingDecision,
        Phase,
        Publication,
        ReviewInput,
        RunStatus,
        StepInput,
        StopRequest,
        TaskInput,
    )

_RETRY = RetryPolicy(maximum_attempts=3)
_SHORT = timedelta(minutes=10)
_AGENT = timedelta(minutes=50)
_HEARTBEAT = timedelta(minutes=1)
_EMIT = timedelta(seconds=10)


class Verdict(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    REVISED = "revised"


class _Stopped(Exception):
    pass


@workflow.defn
class AgentRunWorkflow:
    def __init__(self) -> None:
        self._status: RunStatus | None = None
        self._decisions: dict[str, Decision] = {}
        self._guidance: list[Guidance] = []
        self._gates: dict[str, int] = {}
        self._interrupted = False
        self._stopped = False
        self._run = ""

    @workflow.run
    async def run(self, snapshot: RunSnapshot) -> RunStatus:
        self._run = snapshot.uid
        self._update(snapshot_digest=snapshot.digest)
        await self._emit("request", snapshot.run.objective)
        try:
            status = await self._execute(snapshot)
        except _Stopped:
            status = await self._enter(Phase.STOPPED)
        await workflow.wait_condition(workflow.all_handlers_finished)
        return status

    @workflow.signal
    def decide(self, decision: Decision) -> None:
        self._decisions[decision.id] = decision

    @workflow.signal
    async def guide(self, guidance: Guidance) -> None:
        self._guidance.append(guidance)
        self._interrupted |= guidance.interrupt
        data = {"clientMessageId": guidance.client_message_id, "interrupt": guidance.interrupt}
        await self._emit("guidance", guidance.text, data=data)

    @workflow.signal
    def stop(self, request: StopRequest) -> None:
        self._stopped = True

    @workflow.query
    def status(self) -> RunStatus:
        assert self._status is not None
        return self._status

    async def _execute(self, snapshot: RunSnapshot) -> RunStatus:
        await self._enter(Phase.PLANNING)
        workspace = await self._activity("prepare_workspace", snapshot, Workspace, _SHORT)
        self._update(workspace=workspace)
        step = StepInput(snapshot=snapshot, workspace=workspace)

        plan = await self._agree_plan(step)
        if plan is None:
            return await self._enter(Phase.REJECTED)

        await self._enter(Phase.IMPLEMENTING)
        for task in plan.tasks:
            await self._implement(step, task)

        while True:
            heard = len(self._guidance)
            review = await self._review_until_approved(step, snapshot.limits.max_repair_rounds)
            if not review.approved:
                return await self._enter(Phase.FAILED)
            if snapshot.approvals.push == "Denied":
                return await self._enter(Phase.COMPLETED)
            verdict = await self._gate("publish", snapshot.approvals.push, review.summary, heard)
            if verdict is Verdict.APPROVED:
                break
            if verdict is Verdict.REJECTED:
                return await self._enter(Phase.REJECTED)
            await self._enter(Phase.IMPLEMENTING)
            notes = tuple(g.text for g in self._guidance[heard:])
            await self._implement(step, feedback_task(self._gates["publish"], notes))

        await self._enter(Phase.PUBLISHING)
        publication = await self._activity("publish", step, Publication, _SHORT)
        self._update(publication=publication)
        await self._emit("publication", publication.url or publication.branch)
        return await self._enter(Phase.COMPLETED)

    async def _agree_plan(self, step: StepInput) -> Plan | None:
        while True:
            if self.status().plan_revision:
                await self._enter(Phase.PLANNING)
            heard = len(self._guidance)
            plan = await self._agent("plan", step, Plan)
            revision = self.status().plan_revision + 1
            self._update(plan_revision=revision, total_tasks=len(plan.tasks))
            approval = step.snapshot.approvals.plan
            verdict = await self._gate("plan", approval, plan.describe(), heard)
            if verdict is not Verdict.REVISED:
                return plan if verdict is Verdict.APPROVED else None

    async def _review_until_approved(self, step: StepInput, max_repairs: int) -> Review:
        for attempt in range(max_repairs + 1):
            self._update(repair_round=attempt)
            await self._enter(Phase.REVIEWING)
            validation = await self._agent("validate", step, Validation)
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
        return await self._agent("review", review_input, Review)

    async def _implement(self, step: StepInput, task: PlannedTask) -> None:
        task_input = TaskInput(**dict(step), task=task)
        result = await self._agent("implement", task_input, TaskResult)
        status = self.status()
        self._update(completed_tasks=status.completed_tasks + 1, results=(*status.results, result))

    async def _gate(self, subject: str, approval: Approval, summary: str, heard: int) -> Verdict:
        if approval != "Required":
            return Verdict.APPROVED if approval == "NotRequired" else Verdict.REJECTED
        self._gates[subject] = self._gates.get(subject, 0) + 1
        decision_id = f"{subject}-{self._gates[subject]}"
        previous = self.status().phase
        self._update(pending_decision=PendingDecision(id=decision_id, summary=summary))
        await self._enter(Phase.AWAITING_DECISION)
        await self._emit("decision.requested", summary, decision_id)
        await workflow.wait_condition(
            lambda: decision_id in self._decisions or len(self._guidance) > heard or self._stopped
        )
        self._update(pending_decision=None)
        decision = self._decisions.get(decision_id)
        if decision is None and self._stopped:
            await self._emit("decision.answered", "stopped", decision_id)
            raise _Stopped
        if decision is None:
            verdict, comment = Verdict.REVISED, ""
        else:
            verdict = Verdict.APPROVED if decision.approved else Verdict.REJECTED
            comment = decision.comment
        await self._emit("decision.answered", f"{verdict} {comment}".strip(), decision_id)
        if verdict is Verdict.APPROVED:
            await self._enter(previous)
        return verdict

    async def _agent[T](self, name: str, arg: StepInput, result: type[T]) -> T:
        while True:
            self._interrupted = False
            guided = arg.model_copy(update={"guidance": tuple(g.text for g in self._guidance)})
            handle = workflow.start_activity(
                name,
                guided,
                result_type=result,
                start_to_close_timeout=_AGENT,
                heartbeat_timeout=_HEARTBEAT,
                retry_policy=_RETRY,
                cancellation_type=ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            )
            await workflow.wait_condition(partial(self._settled, handle))
            if handle.done():
                return await handle
            handle.cancel()
            with suppress(ActivityError, asyncio.CancelledError):
                await handle
            if self._stopped:
                raise _Stopped
            await self._emit("interrupted", f"{name} restarted with new guidance")

    def _settled(self, handle: asyncio.Future[Any]) -> bool:
        return handle.done() or self._interrupted or self._stopped

    async def _enter(self, phase: Phase) -> RunStatus:
        if self._stopped and phase is not Phase.STOPPED:
            raise _Stopped
        status = self._update(phase=phase)
        await self._emit("phase", phase.value)
        return status

    async def _emit(
        self,
        kind: EventKind,
        message: str,
        step: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        event = RunEvent(
            run=self._run,
            at=workflow.now(),
            kind=kind,
            message=message,
            step=step,
            data=data or {},
        )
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

import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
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
        TaskCheck,
        TaskResult,
        Validation,
        direct_plan,
        feedback_task,
        fix_task,
        repair_task,
        resolve_conflicts_task,
        takeover_task,
    )
    from epochvane.attachments import event_data, with_image_names
    from epochvane.events import EventKind, RunEvent
    from epochvane.resolution import (
        IMPLEMENTER,
        PLANNER,
        REVIEWER,
        TAKEOVER,
        ResolvedRole,
        RunSnapshot,
    )
    from epochvane.resources.profile import Approval
    from epochvane.runtimes import FailureKind
    from epochvane.scm import BaseMerge, Workspace

    from .activities import AGENT_TIMEOUT
    from .checking import STATES, Progress, carried_out, unreviewed
    from .contract import (
        CheckInput,
        Closing,
        Decision,
        Failure,
        FinishInput,
        GateKind,
        Guidance,
        MergeInput,
        PendingDecision,
        Phase,
        Publication,
        ReplanInput,
        ReviewInput,
        RunStatus,
        StepInput,
        StopRequest,
        TaskInput,
    )
    from .describing import summarize_change
    from .failures import failure_of
    from .stopping import STOP_REPLY, is_stop_request

FAILURE_GATES = "failure-gates"
RUN_BUDGET = "run-budget"
STEER_RESUMES = "steer-resumes"
PLAN_EVENTS = "plan-events"
TAKEOVER_OR_ASK = "takeover-or-ask"
CONTINUES = "continues"
CONTINUATION_FAILURES = "continuation-failures"
ON_REQUEST = "publish-on-request"
SKIP_PLANNING = "skip-planning"
CHECK_EACH_TASK = "check-each-task"
BLOCKED_PLANS = "blocked-plans"
REPEATED_REVIEWS = "repeated-reviews"
STOP_MESSAGES = "stop-messages"
UPDATE_FROM_BASE = "update-from-base"
CONSUMED_GUIDANCE = "consumed-guidance"
ATTACHMENTS = "attachments"
INHERITED_IMAGES = "inherited-images"

_RETRY = RetryPolicy(maximum_attempts=3)
_AGENT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=0,
)
_SHORT = timedelta(minutes=10)
_AGENT = timedelta(minutes=50)
_AGENT_MARGIN = timedelta(minutes=10)
_HEARTBEAT = timedelta(minutes=1)
_EMIT = timedelta(seconds=10)
_STEP_ROLES = {
    "plan": PLANNER,
    "replan": PLANNER,
    "implement": IMPLEMENTER,
    "take_over": TAKEOVER,
    "review": REVIEWER,
    "check_task": REVIEWER,
}


class Verdict(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    REVISED = "revised"


class _Stopped(Exception):
    pass


class _Abandoned(Exception):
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
        self._models: dict[str, str] = {}
        self._guided = 0
        self._deadline: datetime | None = None
        self._validation: Validation | None = None
        self._repairs = 0
        self._planned = 0
        self._last_review: Review | None = None
        self._resolved: tuple[str, ...] | None = None

    @workflow.run
    async def run(self, snapshot: RunSnapshot) -> RunStatus:
        self._run = snapshot.uid
        self._update(snapshot_digest=snapshot.digest)
        data = (
            {"clientMessageId": snapshot.run.client_message_id}
            if snapshot.run.client_message_id
            else None
        )
        if snapshot.attachments and workflow.patched(ATTACHMENTS):
            data = {**(data or {}), "attachments": event_data(snapshot.attachments)}
        await self._emit("request", snapshot.run.objective, data=data)
        try:
            status = await self._execute(snapshot)
        except _Abandoned:
            status = await self._enter(Phase.FAILED, final=True)
        except _Stopped:
            status = await self._enter(Phase.STOPPED)
        await workflow.wait_condition(workflow.all_handlers_finished)
        return status

    @workflow.signal
    def decide(self, decision: Decision) -> None:
        self._decisions[decision.id] = decision

    @workflow.signal
    async def guide(self, guidance: Guidance) -> None:
        if is_stop_request(guidance.text) and workflow.patched(STOP_MESSAGES):
            data = {"clientMessageId": guidance.client_message_id, "interrupt": guidance.interrupt}
            await self._emit("guidance", guidance.text, data=data)
            await self._emit("chat.reply", STOP_REPLY, step="stop")
            self._stopped = True
            return
        has_images = bool(guidance.attachments) and workflow.patched(ATTACHMENTS)
        if has_images:
            self._guidance.append(
                guidance.model_copy(
                    update={"text": with_image_names(guidance.text, guidance.attachments)}
                )
            )
        else:
            self._guidance.append(guidance)
        self._interrupted |= guidance.interrupt
        data: dict[str, Any] = {
            "clientMessageId": guidance.client_message_id,
            "interrupt": guidance.interrupt,
        }
        if has_images:
            data["attachments"] = event_data(guidance.attachments)
        await self._emit("guidance", guidance.text, data=data)

    @workflow.signal
    def stop(self, request: StopRequest) -> None:
        self._stopped = True

    @workflow.query
    def status(self) -> RunStatus:
        assert self._status is not None
        return self._status

    def _describe(self, step: StepInput, plan: Plan) -> StepInput:
        run, continuation = step.snapshot.run, step.snapshot.continuation
        earlier = continuation.change if continuation else None
        change = summarize_change(plan, run.objective, earlier, run.update_from_base)
        self._update(change=change)
        return step.model_copy(update={"change": change})

    async def _execute(self, snapshot: RunSnapshot) -> RunStatus:
        await self._enter(Phase.PLANNING)
        if snapshot.continuation is not None and workflow.patched(CONTINUES):
            try:
                workspace = await self._activity("continue_workspace", snapshot, Workspace, _SHORT)
            except ActivityError as error:
                failure = failure_of(error, "continue_workspace", None, None)
                return await self._fail(failure)
        else:
            workspace = await self._activity("prepare_workspace", snapshot, Workspace, _SHORT)
        self._update(workspace=workspace)
        if snapshot.continuation is not None and snapshot.continuation.change is not None:
            self._update(change=snapshot.continuation.change)
        step = StepInput(snapshot=snapshot, workspace=workspace)

        if snapshot.run.update_from_base and workflow.patched(UPDATE_FROM_BASE):
            try:
                step, plan, review = await self._update_branch(step)
            except ActivityError as error:
                return await self._fail(failure_of(error, "update", None, None))
            return await self._deliver(step, plan, review)

        plan = await self._agree_plan(step)
        if plan is None:
            return await self._enter(Phase.REJECTED)
        self._describe(step, plan)

        await self._enter(Phase.IMPLEMENTING)
        if snapshot.limits.check_each_task and workflow.patched(CHECK_EACH_TASK):
            plan = await self._build_checked(step, plan)
            if plan is None:
                return await self._enter(Phase.REJECTED)
        else:
            for done, task in enumerate(plan.tasks, start=1):
                await self._implement(step, task)
                self._update(completed_tasks=done)

        return await self._deliver(step, plan)

    async def _update_branch(self, step: StepInput) -> tuple[StepInput, Plan, Review | None]:
        base_branch = step.snapshot.project.repository.default_branch
        merge = await self._activity("merge_base", step, BaseMerge, _SHORT)
        conflicted = merge.files
        if merge.status == "current":
            summary = f"{step.workspace.branch} already contains the latest {base_branch}."
        else:
            summary = f"Merged {base_branch} into {step.workspace.branch}."
        plan = Plan(summary=summary, tasks=(), title=f"Merge {base_branch}")
        if merge.status == "conflicts":
            plan, merge = await self._resolve_conflicts(step, base_branch, conflicted)
        workspace = step.workspace.model_copy(update={"base": merge.base})
        self._update(workspace=workspace)
        step = step.model_copy(update={"workspace": workspace})
        self._resolved = conflicted
        if conflicted:
            return step, plan, None
        await self._enter(Phase.REVIEWING)
        validation = await self._agent("validate", step, Validation)
        self._validation = validation
        if not validation.passed or self._guidance:
            return step, plan, None
        review = Review(approved=True, summary=f"{summary} Validation passed.")
        self._update(review=review)
        return step, plan, review

    async def _resolve_conflicts(
        self, step: StepInput, base_branch: str, files: tuple[str, ...]
    ) -> tuple[Plan, BaseMerge]:
        task = resolve_conflicts_task(base_branch, files)
        plan = Plan(
            summary=f"Merge {base_branch} into {step.workspace.branch} and resolve "
            f"{len(files)} conflicted file(s).",
            tasks=(task,),
            title=f"Merge {base_branch}",
        )
        self._update(plan_revision=1, total_tasks=1)
        if workflow.patched(PLAN_EVENTS):
            data = {"revision": 1, "tasks": [{"id": task.id, "title": task.title}]}
            await self._emit("plan", plan.summary, "plan-1", data)
        await self._enter(Phase.IMPLEMENTING)
        attempt = tries = 0
        while True:
            await self._implement(step, task, attempt=attempt)
            merge = await self._activity(
                "commit_merge", MergeInput(**dict(step), files=files), BaseMerge, _SHORT
            )
            if merge.status == "merged":
                self._update(completed_tasks=1)
                return plan, merge
            attempt += 1
            tries += 1
            task = resolve_conflicts_task(base_branch, files, merge.files)
            if tries > step.snapshot.limits.max_repair_rounds:
                listing = "\n".join(f"- {path}" for path in merge.files)
                summary = (
                    f"Conflict markers are still in:\n{listing}\n\n"
                    "Approve to try again, send guidance to steer it, or reject to end the run."
                )
                verdict = await self._gate("conflicts", "Required", summary, len(self._guidance))
                if verdict is Verdict.REJECTED:
                    raise _Abandoned
                await self._enter(Phase.IMPLEMENTING)
                tries = 0

    async def _deliver(
        self, step: StepInput, plan: Plan, review: Review | None = None
    ) -> RunStatus:
        step = self._describe(step, plan)
        snapshot = step.snapshot
        while True:
            heard = len(self._guidance)
            if review is None:
                review = await self._review_until_approved(step, snapshot.limits.max_repair_rounds)
                if not review.approved and workflow.patched(TAKEOVER_OR_ASK):
                    review = await self._take_over_or_ask(step, review)
            if not review.approved:
                return await self._enter(Phase.FAILED)
            if workflow.patched(CONSUMED_GUIDANCE):
                heard = max(heard, self._guided)
            if snapshot.approvals.push == "Denied":
                return await self._enter(Phase.COMPLETED)
            if snapshot.approvals.push == "OnRequest" and workflow.patched(ON_REQUEST):
                unheard = self._guidance[max(heard, self._guided) :]
                if not unheard:
                    finished = await self._finish(step, plan, review)
                    if finished is not None:
                        return finished
                    unheard = self._guidance[max(heard, self._guided) :]
                self._gates["publish"] = self._gates.get("publish", 0) + 1
                await self._enter(Phase.IMPLEMENTING)
                notes = tuple(g.text for g in unheard)
                await self._implement(step, feedback_task(self._gates["publish"], notes))
                review = None
                continue
            verdict = await self._gate("publish", snapshot.approvals.push, review.summary, heard)
            if verdict is Verdict.APPROVED:
                break
            if verdict is Verdict.REJECTED:
                return await self._enter(Phase.REJECTED)
            await self._enter(Phase.IMPLEMENTING)
            notes = tuple(g.text for g in self._guidance[heard:])
            await self._implement(step, feedback_task(self._gates["publish"], notes))
            review = None

        await self._enter(Phase.PUBLISHING)
        try:
            publication = await self._activity("publish", step, Publication, _SHORT)
        except ActivityError as error:
            if not workflow.patched(CONTINUATION_FAILURES):
                raise
            failure = failure_of(error, "publish", None, None)
            self._update(failure=failure)
            return await self._enter(Phase.FAILED, final=True)
        self._update(publication=publication)
        await self._emit("publication", publication.url or publication.branch)
        return await self._enter(Phase.COMPLETED)

    async def _finish(self, step: StepInput, plan: Plan, review: Review) -> RunStatus | None:
        seen = len(self._guidance)
        summary = review.summary if REVIEWER in step.snapshot.roles else plan.summary
        finish_input = FinishInput(**dict(step), summary=summary)
        try:
            closing = await self._activity("finish", finish_input, Closing, _SHORT)
        except ActivityError as error:
            return await self._fail(failure_of(error, "finish", None, None))
        if len(self._guidance) > seen:
            return None
        files = [file.model_dump(mode="json", by_alias=True) for file in closing.files]
        await self._emit("closing", closing.message, data={"files": files})
        return await self._enter(Phase.COMPLETED)

    def _needs_planning_for_images(self, snapshot: RunSnapshot) -> bool:
        inherited = (
            snapshot.continuation is not None
            and snapshot.continuation.has_images
            and workflow.patched(INHERITED_IMAGES)
        )
        if not snapshot.attachments and not inherited:
            return False
        if not workflow.patched(ATTACHMENTS):
            return False
        if IMPLEMENTER not in snapshot.roles:
            return True
        return not all(
            self._role_sees_images(snapshot.roles[name])
            for name in (IMPLEMENTER, TAKEOVER)
            if name in snapshot.roles
        )

    def _role_sees_images(self, role: ResolvedRole) -> bool:
        if role.fallback is not None and role.fallback not in role.permitted_models:
            return False
        candidates = [role, *(role.using(name) for name in role.permitted_models)]
        return all(candidate.model.vision for candidate in candidates)

    async def _agree_plan(self, step: StepInput) -> Plan | None:
        snapshot = step.snapshot
        direct = snapshot.run.skip_planning and snapshot.approvals.plan == "NotRequired"
        if (
            direct
            and not self._needs_planning_for_images(snapshot)
            and workflow.patched(SKIP_PLANNING)
        ):
            plan = direct_plan(snapshot.run.objective)
            self._update(plan_revision=1, total_tasks=len(plan.tasks))
            return plan
        while True:
            if self.status().plan_revision:
                await self._enter(Phase.PLANNING)
            heard = len(self._guidance)
            plan = await self._plan_or_ask("plan", step)
            if plan is None:
                return None
            heard = max(heard, self._guided)
            revision = self.status().plan_revision + 1
            self._update(plan_revision=revision, total_tasks=len(plan.tasks))
            if workflow.patched(PLAN_EVENTS):
                # the plan is shown whether or not it needs approval, so a client can list its tasks
                tasks = [{"id": task.id, "title": task.title} for task in plan.tasks]
                data = {"revision": revision, "tasks": tasks}
                await self._emit("plan", plan.summary, f"plan-{revision}", data)
            approval = step.snapshot.approvals.plan
            verdict = await self._gate("plan", approval, plan.describe(), heard)
            if verdict is not Verdict.REVISED:
                return plan if verdict is Verdict.APPROVED else None

    async def _plan_or_ask(self, name: str, arg: StepInput) -> Plan | None:
        while True:
            heard = len(self._guidance)
            plan = await self._agent(name, arg, Plan)
            if not plan.blocked or not workflow.patched(BLOCKED_PLANS):
                return plan
            summary = (
                f"A run cannot do this request: {plan.blocked}\n\n"
                "Send a message to plan again with your guidance, approve to plan again as it is "
                "(for example after doing the missing step yourself), or reject to end the run."
            )
            verdict = await self._gate("blocked", "Required", summary, max(heard, self._guided))
            if verdict is Verdict.REJECTED:
                return None
            self._guided = len(self._guidance)
            if verdict is Verdict.REVISED:
                await self._enter(Phase.PLANNING)

    async def _review_until_approved(self, step: StepInput, max_repairs: int) -> Review:
        for attempt in range(max_repairs + 1):
            self._update(repair_round=attempt)
            await self._enter(Phase.REVIEWING)
            validation = await self._agent("validate", step, Validation)
            self._validation = validation
            review = await self._review(step, validation)
            approved = review.approved and validation.passed
            review = review.model_copy(update={"approved": approved})
            self._update(review=review)
            if approved or attempt == max_repairs or self._repeated(review):
                return review
            await self._enter(Phase.IMPLEMENTING)
            self._repairs += 1
            await self._implement(step, repair_task(self._repairs, review.issues, validation))
        raise AssertionError("unreachable")

    async def _take_over_or_ask(self, step: StepInput, review: Review) -> Review:
        """Repairs ran out. The takeover role, if the profile has one, finishes the work; if the
        review still fails, you are asked: more rounds, guidance, or end the run."""
        rounds = step.snapshot.limits.max_repair_rounds
        if TAKEOVER in step.snapshot.roles and not self._repeated(review):
            model = step.snapshot.roles[TAKEOVER].model_name
            message = f"the review still fails after {rounds} repair rounds; {model} takes over"
            await self._emit("takeover", message, "takeover", {"issues": list(review.issues)})
            await self._enter(Phase.IMPLEMENTING)
            validation = self._validation or Validation(passed=False, report="")
            await self._implement(step, takeover_task(review.issues, validation), "take_over")
            review = await self._review_until_approved(step, 0)
        while not review.approved:
            if self._repeated(review):
                review = await self._ask_about_repeat(step, review)
                continue
            heard = len(self._guidance)
            issues = "\n".join(f"- {issue}" for issue in review.issues) or "- validation failed"
            summary = (
                f"The change is still not approved:\n{issues}\n\n"
                f"The repair budget of {rounds} rounds is used up. Approving runs up to "
                f"{rounds + 1} more repair rounds; send guidance to steer the next one, "
                "or reject to end the run."
            )
            verdict = await self._gate("repairs", "Required", summary, heard)
            if verdict is Verdict.REJECTED:
                return review
            await self._enter(Phase.IMPLEMENTING)
            if verdict is Verdict.REVISED:
                notes = tuple(g.text for g in self._guidance[heard:])
                if workflow.patched(CONSUMED_GUIDANCE):
                    self._guided = len(self._guidance)
                task = feedback_task(self._steers(), notes, "steer")
            else:
                self._repairs += 1
                validation = self._validation or Validation(passed=False, report="")
                task = repair_task(self._repairs, review.issues, validation)
            await self._implement(step, task)
            review = await self._review_until_approved(step, rounds)
        return review

    def _repeated(self, review: Review) -> bool:
        return bool(review.repeats) and workflow.patched(REPEATED_REVIEWS)

    def _steers(self) -> int:
        return self._gates.get("repairs", 0) + self._gates.get("repeated", 0)

    async def _ask_about_repeat(self, step: StepInput, review: Review) -> Review:
        heard = len(self._guidance)
        repeated = "\n".join(f"- {issue}" for issue in review.repeats)
        summary = (
            "The review asks for the same thing again and the last change did not affect it:\n"
            f"{repeated}\n\n"
        )
        if self._validation is not None and not self._validation.passed:
            summary += "Validation is failing too.\n"
        summary += (
            "Approve to accept the change as it is, reject to stop the run, "
            "or send guidance to have it changed."
        )
        verdict = await self._gate("repeated", "Required", summary, heard)
        if verdict is Verdict.APPROVED:
            accepted = review.model_copy(
                update={
                    "approved": True,
                    "repeats": (),
                    "summary": "Accepted by the operator with an open issue: "
                    + "; ".join(review.repeats),
                }
            )
            self._update(review=accepted)
            self._last_review = None
            return accepted
        if verdict is Verdict.REJECTED:
            raise _Stopped
        await self._enter(Phase.IMPLEMENTING)
        notes = tuple(g.text for g in self._guidance[heard:])
        if workflow.patched(CONSUMED_GUIDANCE):
            self._guided = len(self._guidance)
        await self._implement(step, feedback_task(self._steers(), notes, "steer"))
        return await self._review_until_approved(step, step.snapshot.limits.max_repair_rounds)

    async def _review(self, step: StepInput, validation: Validation) -> Review:
        if "reviewer" not in step.snapshot.roles:
            return Review(approved=validation.passed, summary=validation.report)
        review_input = ReviewInput(
            **dict(step), validation=validation, previous=self._last_review, resolved=self._resolved
        )
        review = await self._agent("review", review_input, Review)
        self._last_review = None if review.approved else review
        return review

    async def _implement(
        self, step: StepInput, task: PlannedTask, activity: str = "implement", attempt: int = 0
    ) -> None:
        task_input = TaskInput(**dict(step), task=task, attempt=attempt)
        result = await self._agent(activity, task_input, TaskResult)
        self._update(results=(*self.status().results, result))

    async def _build_checked(self, step: StepInput, plan: Plan) -> Plan | None:
        self._planned = len(plan.tasks)
        finished: tuple[PlannedTask, ...] = ()
        remaining, revisions = plan.tasks, 0
        while remaining:
            check = await self._complete(step, remaining[0], revisions)
            if check.decision == "revise":
                revisions += 1
                revised = await self._replan(step, finished, remaining, check)
                if revised is None:
                    return None
                plan, remaining = revised, revised.tasks[len(finished) :]
                continue
            finished, remaining = (*finished, remaining[0]), remaining[1:]
            self._update(completed_tasks=len(finished))
        return plan

    async def _replan(
        self,
        step: StepInput,
        finished: tuple[PlannedTask, ...],
        remaining: tuple[PlannedTask, ...],
        check: TaskCheck,
    ) -> Plan | None:
        while True:
            await self._enter(Phase.PLANNING)
            heard = len(self._guidance)
            replan_input = ReplanInput(
                **dict(step),
                finished=finished,
                remaining=remaining,
                check=check,
                first=self._planned + 1,
            )
            rest = await self._plan_or_ask("replan", replan_input)
            if rest is None:
                return None
            heard = max(heard, self._guided)
            self._planned += len(rest.tasks)
            plan = Plan(summary=rest.summary, tasks=(*finished, *rest.tasks), title=rest.title)
            revision = self.status().plan_revision + 1
            self._update(plan_revision=revision, total_tasks=len(plan.tasks))
            tasks = [
                {"id": t.id, "title": t.title, "done": i < len(finished)}
                for i, t in enumerate(plan.tasks)
            ]
            await self._emit(
                "plan", plan.summary, f"plan-{revision}", {"revision": revision, "tasks": tasks}
            )
            verdict = await self._gate("plan", step.snapshot.approvals.plan, plan.describe(), heard)
            if verdict is Verdict.REJECTED:
                return None
            if verdict is Verdict.APPROVED:
                await self._enter(Phase.IMPLEMENTING)
                return plan

    async def _complete(self, step: StepInput, task: PlannedTask, revisions: int) -> TaskCheck:
        base = await self._agent("task_base", step, str)
        limits, can_take_over = step.snapshot.limits, TAKEOVER in step.snapshot.roles
        progress = Progress(revisions=revisions)
        built, activity, attempt = task, "implement", 0
        while True:
            task_input = TaskInput(**dict(step), task=built, attempt=attempt, watch=True)
            result = await self._agent(activity, task_input, TaskResult)
            self._update(results=(*self.status().results, result))
            test = await self._test(step, task)
            check = await self._check(step, task, base, attempt, test, result.loop)
            check = carried_out(check, test, progress, limits, can_take_over)
            await self._emit_check(task, check)
            if check.decision == "ask":
                check = await self._ask_about(task, check)
                progress = Progress(revisions=revisions)
                await self._emit_check(task, check)
            if check.decision in ("accept", "revise"):
                return check
            if check.decision == "take_over":
                activity, progress = "take_over", replace(progress, taken_over=True)
            else:
                activity, progress = "implement", replace(progress, fixes=progress.fixes + 1)
            attempt += 1
            built = fix_task(task, check, test)

    async def _test(self, step: StepInput, task: PlannedTask) -> Validation | None:
        if not task.test.strip():
            return None
        return await self._agent("test_task", TaskInput(**dict(step), task=task), Validation)

    async def _check(
        self,
        step: StepInput,
        task: PlannedTask,
        base: str,
        attempt: int,
        test: Validation | None,
        loop: str,
    ) -> TaskCheck:
        if REVIEWER not in step.snapshot.roles:
            return unreviewed(test, loop)
        check_input = CheckInput(
            **dict(step), task=task, base=base, attempt=attempt, test=test, loop=loop
        )
        return await self._agent("check_task", check_input, TaskCheck)

    async def _emit_check(self, task: PlannedTask, check: TaskCheck) -> None:
        state = STATES[check.decision]
        data = {"state": state, "decision": check.decision, "issues": list(check.issues)}
        await self._emit("task.check", f"{state}: {check.summary}", task.id, data)

    async def _ask_about(self, task: PlannedTask, check: TaskCheck) -> TaskCheck:
        heard = len(self._guidance)
        issues = "\n".join(f"- {issue}" for issue in check.issues)
        summary = (
            f'Task "{task.title}" needs your decision: {check.summary}\n'
            f"{issues}\n"
            "Approve to go on with the task as it is, send guidance to have it fixed, "
            "or reject to end the run."
        )
        verdict = await self._gate("check", "Required", summary, heard)
        if verdict is Verdict.REJECTED:
            raise _Abandoned
        if verdict is Verdict.REVISED:
            await self._enter(Phase.IMPLEMENTING)
            return TaskCheck(
                decision="fix",
                summary="following your guidance",
                issues=(*check.issues, *(g.text for g in self._guidance[heard:])),
            )
        return TaskCheck(decision="accept", summary="accepted by the operator")

    async def _gate(self, subject: str, approval: Approval, summary: str, heard: int) -> Verdict:
        if approval != "Required":
            return Verdict.APPROVED if approval == "NotRequired" else Verdict.REJECTED
        decision_id, previous = await self._request(subject, summary)
        await workflow.wait_condition(
            lambda: decision_id in self._decisions or len(self._guidance) > heard or self._stopped
        )
        decision = await self._settle(decision_id)
        if decision is None:
            verdict, comment = Verdict.REVISED, ""
        else:
            verdict = Verdict.APPROVED if decision.approved else Verdict.REJECTED
            comment = decision.comment
        await self._emit("decision.answered", f"{verdict} {comment}".strip(), decision_id)
        if verdict is Verdict.APPROVED:
            await self._enter(previous)
        return verdict

    async def _resolve(
        self, kind: GateKind, summary: str, failure: Failure, models: tuple[str, ...] = ()
    ) -> Decision:
        data = {
            "kind": kind,
            "failure": failure.model_dump(mode="json", by_alias=True),
            "models": list(models),
        }
        decision_id, previous = await self._request(kind, summary, kind, failure, models, data)
        while True:
            await workflow.wait_condition(lambda: decision_id in self._decisions or self._stopped)
            decision = self._decisions.get(decision_id)
            if decision is None or not decision.approved or decision.model in (None, *models):
                break
            del self._decisions[decision_id]
            choices = ", ".join(models) or "none"
            refusal = f"{decision.model} is not permitted here; permitted models: {choices}"
            await self._emit("decision.refused", refusal, decision_id)
        decision = await self._settle(decision_id)
        assert decision is not None
        if not decision.approved:
            await self._emit("decision.answered", "abandoned", decision_id)
            return decision
        answer = "continue" if kind == "budget" else "retry"
        if decision.model:
            answer = f"{answer} with {decision.model}"
        await self._emit("decision.answered", f"{answer} {decision.comment}".strip(), decision_id)
        await self._enter(previous)
        return decision

    async def _request(
        self,
        subject: str,
        summary: str,
        kind: GateKind = "approval",
        failure: Failure | None = None,
        models: tuple[str, ...] = (),
        data: dict[str, Any] | None = None,
    ) -> tuple[str, Phase]:
        self._gates[subject] = self._gates.get(subject, 0) + 1
        decision_id = f"{subject}-{self._gates[subject]}"
        previous = self.status().phase
        pending = PendingDecision(
            id=decision_id, summary=summary, kind=kind, failure=failure, models=models
        )
        self._update(pending_decision=pending)
        await self._enter(Phase.AWAITING_DECISION)
        await self._emit("decision.requested", summary, decision_id, data)
        return decision_id, previous

    async def _settle(self, decision_id: str) -> Decision | None:
        self._update(pending_decision=None)
        decision = self._decisions.get(decision_id)
        if decision is None and self._stopped:
            await self._emit("decision.answered", "stopped", decision_id)
            raise _Stopped
        return decision

    async def _agent[T](self, name: str, arg: StepInput, result: type[T]) -> T:
        role = _STEP_ROLES.get(name)
        fallback: str | None = None
        while True:
            await self._within_budget(arg.snapshot)
            try:
                return await self._attempt(name, self._routed(arg, role, fallback), result)
            except ActivityError as error:
                if not workflow.patched(FAILURE_GATES):
                    raise
                model = self._model(arg.snapshot, role, fallback)
                failure = failure_of(error, name, role, model)
                arg = arg.model_copy(update={"resume": failure.session})
                if fallback is None and (fallback := self._fallback(arg.snapshot, role, failure)):
                    await self._fall_back(failure, fallback)
                    continue
                fallback = None
                await self._recover(arg.snapshot, role, failure)

    async def _attempt[T](self, name: str, arg: StepInput, result: type[T]) -> T:
        timeout = _AGENT
        if role := _STEP_ROLES.get(name):
            timeout = (arg.snapshot.roles[role].timeout or AGENT_TIMEOUT) + _AGENT_MARGIN
        steered = False
        while True:
            self._interrupted = False
            guidance = tuple(g.text for g in self._guidance)
            if steered:
                self._guided = len(guidance)
            attachments = tuple(
                attachment for item in self._guidance for attachment in item.attachments
            )
            guided = arg.model_copy(
                update={"guidance": guidance, "steered": steered, "attachments": attachments}
            )
            handle = workflow.start_activity(
                name,
                guided,
                result_type=result,
                start_to_close_timeout=timeout,
                heartbeat_timeout=_HEARTBEAT,
                retry_policy=_AGENT_RETRY,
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
            steered = workflow.patched(STEER_RESUMES)
            await self._emit("interrupted", f"{name} restarted with new guidance")

    def _routed(self, arg: StepInput, role: str | None, fallback: str | None) -> StepInput:
        model = fallback or (self._models.get(role) if role else None)
        if role is None or model is None:
            return arg
        roles = {**arg.snapshot.roles, role: arg.snapshot.roles[role].using(model)}
        snapshot = arg.snapshot.model_copy(update={"roles": roles})
        return arg.model_copy(update={"snapshot": snapshot})

    def _model(self, snapshot: RunSnapshot, role: str | None, fallback: str | None) -> str | None:
        if role is None:
            return None
        return fallback or self._models.get(role) or snapshot.roles[role].model_name

    def _fallback(self, snapshot: RunSnapshot, role: str | None, failure: Failure) -> str | None:
        if role is None or failure.kind is FailureKind.INFRASTRUCTURE:
            return None
        fallback = snapshot.roles[role].fallback
        return fallback if fallback and fallback != failure.model else None

    async def _fall_back(self, failure: Failure, model: str) -> None:
        message = f"{failure.step} failed ({failure.kind}): {failure.message}; trying {model}"
        data = {"failure": failure.kind.value, "fallback": model, "diagnostic": failure.diagnostic}
        await self._emit("agent.retrying", message, failure.step, data)

    async def _recover(self, snapshot: RunSnapshot, role: str | None, failure: Failure) -> None:
        self._update(failure=failure)
        permitted = snapshot.roles[role].permitted_models if role else ()
        models = tuple(model for model in permitted if model != failure.model)
        decision = await self._resolve("failure", failure.describe(), failure, models)
        if not decision.approved:
            raise _Abandoned
        self._update(failure=None)
        self._guided = len(self._guidance)
        if role and decision.model:
            self._models[role] = decision.model
            self._update(models=dict(self._models))

    async def _within_budget(self, snapshot: RunSnapshot) -> None:
        budget = snapshot.limits.max_run_duration
        if budget is None:
            return
        deadline = self._deadline or workflow.info().start_time + budget
        if workflow.now() < deadline or not workflow.patched(RUN_BUDGET):
            return
        failure = Failure(
            kind=FailureKind.TIMEOUT,
            step="budget",
            message=f"the run has used its {budget} maxRunDuration budget",
        )
        self._update(failure=failure)
        summary = f"{failure.message}. Continue for another {budget}, or abandon the run?"
        decision = await self._resolve("budget", summary, failure)
        if not decision.approved:
            raise _Abandoned
        self._update(failure=None)
        self._deadline = workflow.now() + budget

    def _settled(self, handle: asyncio.Future[Any]) -> bool:
        return handle.done() or self._interrupted or self._stopped

    async def _enter(self, phase: Phase, final: bool = False) -> RunStatus:
        if self._stopped and phase is not Phase.STOPPED and not final:
            raise _Stopped
        status = self._update(phase=phase)
        await self._emit("phase", phase.value)
        return status

    async def _fail(self, failure: Failure) -> RunStatus:
        self._update(failure=failure)
        data = {"failure": failure.model_dump(mode="json", by_alias=True)}
        prefix = "continuing the parent run failed" if failure.step == "continue_workspace" else ""
        message = f"{prefix}: {failure.message}" if prefix else failure.message
        await self._emit("agent.failed", message, failure.step, data)
        return await self._enter(Phase.FAILED, final=True)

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

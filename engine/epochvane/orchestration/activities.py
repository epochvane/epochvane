import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from functools import partial, wraps
from pathlib import Path
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

from epochvane.agents import (
    Plan,
    Review,
    Route,
    TaskCheck,
    TaskResult,
    Validation,
    attachments_note,
    checker_prompt,
    continuation_prompt,
    implementer_prompt,
    parse_check,
    parse_plan,
    parse_review,
    parse_route,
    planner_prompt,
    replanner_prompt,
    resumed_prompt,
    reviewer_prompt,
    route_prompt,
    steered_prompt,
)
from epochvane.attachments import AttachmentStore, event_data, with_image_names
from epochvane.config.secrets import EnvSecretResolver, SecretResolver
from epochvane.events import EventKind, EventSink, Redactor, RunEvent
from epochvane.models import GatewayError, ModelGateway, Traffic
from epochvane.resolution import (
    IMPLEMENTER,
    PLANNER,
    REVIEWER,
    TAKEOVER,
    ChangeSummary,
    ResolvedRole,
    RunSnapshot,
)
from epochvane.resources.project import Repository
from epochvane.runtimes import (
    AgentActivity,
    AgentRequest,
    AgentUsage,
    FailureKind,
    Liveness,
    Looping,
    ProgressWatchdog,
    RuntimeAdapter,
    RuntimeFailure,
    Shell,
    scrub_state,
    unless_looping,
    watched,
)
from epochvane.sandboxes import Sandbox, SandboxProvider, SandboxRequest
from epochvane.scm import (
    BaseMerge,
    ChangeRequest,
    Checkpoint,
    ContinuationWorkspaceError,
    Git,
    GitError,
    LegacyWorkspaceError,
    Workspace,
    access_env,
    change_request_for,
    find_change_request,
    open_pull_request,
)

from .closing import closing_message
from .contract import (
    BranchCheck,
    BranchVerdict,
    CheckInput,
    Closing,
    FinishInput,
    MergeInput,
    Publication,
    PublishInput,
    ReplanInput,
    ReviewInput,
    RouteInput,
    StepInput,
    TaskInput,
)
from .describing import change_body, requested_change
from .failures import AgentFailure, classify

AGENT_TIMEOUT = timedelta(hours=24)
STALL_TIMEOUT = timedelta(minutes=30)
COMMAND_TIMEOUT = timedelta(minutes=10)
QUIET_NOTICE = timedelta(minutes=2)
PARTIAL_LIMIT = 2000
INVALID_REPLY_LIMIT = 3
SESSION_MARKER = ".epochvane-session"
WORKSPACE_GONE = "epochvane.workspace_gone"
PUBLISH_FAILED = "epochvane.publish_failed"
ROUTE_FALLBACK = (
    "I could not work out what kind of request this is, so I am treating it "
    "as new work and planning it."
)
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")

type _Activity[A, R] = Callable[["RunActivities", A], Awaitable[R]]


def _recoverable[A: StepInput, R](role: str) -> Callable[[_Activity[A, R]], _Activity[A, R]]:
    def decorate(run: _Activity[A, R]) -> _Activity[A, R]:
        @wraps(run)
        async def recover(self: "RunActivities", step: A) -> R:
            try:
                return await run(self, step)
            except Exception as error:
                failure = classify(error).masked(Redactor())
                await self._report(step, role, failure)
                raise failure.application_error() from None

        return recover

    return decorate


def _change(step: StepInput) -> ChangeSummary:
    return step.change or requested_change(step.snapshot.run.objective)


def _build_watchdog(task_input: TaskInput) -> ProgressWatchdog | None:
    if not task_input.watch:
        return None
    limits = task_input.snapshot.limits
    return ProgressWatchdog(
        limits.max_repeated_test_runs,
        limits.max_scratch_files,
        test_commands=(task_input.task.test, *task_input.snapshot.project.validation.commands),
        roots=(task_input.workspace.path, "/workspace"),
    )


class RunActivities:
    def __init__(
        self,
        runtimes: Mapping[str, RuntimeAdapter],
        sandboxes: SandboxProvider,
        workspaces: Path,
        events: EventSink,
        git: Git | None = None,
        gateway: ModelGateway | None = None,
        heartbeat_every: timedelta = timedelta(seconds=10),
        quiet_notice: timedelta = QUIET_NOTICE,
        secrets: SecretResolver | None = None,
        attachments: AttachmentStore | None = None,
    ) -> None:
        self._attachments = attachments
        self._secrets = secrets or EnvSecretResolver()
        self._heartbeat_every = heartbeat_every
        self._quiet_notice = quiet_notice
        self._events = events
        self._runtimes = runtimes
        self._sandboxes = sandboxes
        self._gateway = gateway
        self._workspaces = workspaces
        self._git = git or Git()

    @activity.defn(name="emit")
    async def emit(self, event: RunEvent) -> None:
        await self._events.emit(event)

    def _git_for(self, repository: Repository) -> Git:
        return self._git.with_env(access_env(repository, self._secrets))

    @activity.defn(name="prepare_workspace")
    async def prepare_workspace(self, snapshot: RunSnapshot) -> Workspace:
        repository = snapshot.project.repository
        try:
            return await self._git_for(repository).clone(
                repository.url,
                repository.default_branch,
                snapshot.branch,
                self._workspaces / snapshot.uid,
            )
        except LegacyWorkspaceError as error:
            raise ApplicationError(str(error), non_retryable=True) from error

    @activity.defn(name="continue_workspace")
    async def continue_workspace(self, snapshot: RunSnapshot) -> Workspace:
        continuation = snapshot.continuation
        assert continuation is not None
        parent_uid = continuation.parent_uid
        parent = Workspace(
            path=str(self._workspaces / parent_uid),
            branch=continuation.branch,
            base=continuation.base,
        )
        repository = snapshot.project.repository
        try:
            workspace = await self._git_for(repository).continue_from(
                repository.url, repository.default_branch, parent, self._workspaces / snapshot.uid
            )
        except (LegacyWorkspaceError, ContinuationWorkspaceError) as error:
            raise ApplicationError(str(error), non_retryable=True) from error
        if self._attachments is not None:
            self._attachments.inherit(parent_uid, snapshot.uid)
        return workspace

    @activity.defn(name="check_branch")
    async def check_branch(self, check: BranchCheck) -> BranchVerdict:
        repository = check.repository
        base = repository.default_branch
        try:
            git = self._git_for(repository)
            foreign = await git.has_foreign_commits(repository.url, base, check.branch)
        except GitError as error:
            raise ApplicationError(Redactor().text(str(error))) from None
        if not foreign:
            return BranchVerdict()
        return BranchVerdict(
            refusal=(
                f"branch {check.branch} already has commits that are not in {base}; "
                "a run never publishes over existing work, so continue the run that made them "
                "or use another branch"
            )
        )

    @activity.defn(name="change_request")
    async def change_request(self, query: BranchCheck) -> ChangeRequest | None:
        try:
            env = access_env(query.repository, self._secrets)
            return await change_request_for(query.repository, query.branch, env)
        except GitError as error:
            raise ApplicationError(Redactor().text(str(error))) from None

    @activity.defn(name="plan")
    @_recoverable(PLANNER)
    async def plan(self, step: StepInput) -> Plan:
        prompt = planner_prompt(step.snapshot, step.guidance)
        return await self._agent(step, PLANNER, "plan", prompt, parse_plan)

    @activity.defn(name="route")
    @_recoverable(PLANNER)
    async def route(self, request: RouteInput) -> Route:
        prompt = route_prompt(
            request.snapshot,
            with_image_names(request.message, request.attachments),
            request.summary,
            request.plan,
            request.files,
        )
        route = await self._agent(
            request,
            PLANNER,
            "route",
            prompt,
            parse_route,
            state_key=_route_state_key(request.client_message_id),
        )
        await self._store_route_message(request)
        await self._emit(request, "chat.reply", route.reply, PLANNER, "route")
        return route

    @activity.defn(name="route_fallback")
    async def route_fallback(self, request: RouteInput) -> None:
        await self._store_route_message(request)
        await self._emit(request, "chat.reply", ROUTE_FALLBACK, PLANNER, "route")

    async def _store_route_message(self, request: RouteInput) -> None:
        data: dict[str, Any] = {"clientMessageId": request.client_message_id}
        if request.attachments:
            data["attachments"] = event_data(request.attachments)
        await self._emit(request, "chat.message", request.message, step_name="route", data=data)

    @activity.defn(name="implement")
    @_recoverable(IMPLEMENTER)
    async def implement(self, task_input: TaskInput) -> TaskResult:
        return await self._build(task_input, IMPLEMENTER)

    @activity.defn(name="take_over")
    @_recoverable(TAKEOVER)
    async def take_over(self, task_input: TaskInput) -> TaskResult:
        return await self._build(task_input, TAKEOVER)

    async def _build(self, task_input: TaskInput, role: str) -> TaskResult:
        task = task_input.task
        prompt = implementer_prompt(task_input.snapshot, task, task_input.guidance)

        def result(reply: str) -> TaskResult:
            return TaskResult(task_id=task.id, summary=reply[-1000:])

        try:
            done = await self._agent(
                task_input,
                role,
                task.id,
                prompt,
                result,
                state_key=f"{task.id}-attempt-{task_input.attempt}" if task_input.attempt else None,
                watchdog=_build_watchdog(task_input),
            )
        except Looping as loop:
            done = TaskResult(
                task_id=task.id, summary="interrupted: no progress", loop=loop.evidence
            )
        await self._checkpoint(task_input, task.id, task.title, role)
        if done.loop:
            await self._emit(
                task_input,
                "task.check",
                "looping: checking",
                role,
                task.id,
                {"state": "looping", "evidence": done.loop},
            )
        return done

    async def _checkpoint(
        self, step: StepInput, step_name: str, title: str, role: str = IMPLEMENTER
    ) -> None:
        # a client can follow the changes from this; failing to record it never fails the task
        try:
            checkpoint = await self._git.checkpoint(
                step.workspace,
                Redactor().text(f"{title}\n\nEpochvane run {step.snapshot.run_name}, {step_name}"),
            )
        except GitError as error:
            activity.logger.warning("checkpoint after %s failed: %s", step_name, error)
            return
        if checkpoint is None:
            return
        await self._emit_checkpoint(step, checkpoint, step_name, role)

    async def _emit_checkpoint(
        self, step: StepInput, checkpoint: Checkpoint, step_name: str, role: str = IMPLEMENTER
    ) -> None:
        added = sum(f.added or 0 for f in checkpoint.files)
        removed = sum(f.removed or 0 for f in checkpoint.files)
        count = len(checkpoint.files)
        message = f"{count} file{'s' * (count != 1)} changed (+{added} -{removed})"
        data = checkpoint.model_dump(mode="json", by_alias=True)
        await self._emit(step, "checkpoint", message, role, step_name, data)

    @activity.defn(name="merge_base")
    async def merge_base(self, step: StepInput) -> BaseMerge:
        snapshot, workspace = step.snapshot, step.workspace
        base_branch = snapshot.project.repository.default_branch
        try:
            if not await self._git.merging(workspace):
                if snapshot.publishes_checkpoints:
                    await self._git.advance_to_checkpoint(workspace)
                title = f"Save work before merging {base_branch}"
                await self._git.commit(workspace, title)
            git = self._git_for(snapshot.project.repository)
            merge = await git.merge_base(workspace, base_branch)
            await self._record_merge(step, merge)
        except GitError as error:
            raise ApplicationError(Redactor().text(str(error))) from None
        return merge

    @activity.defn(name="commit_merge")
    async def commit_merge(self, merge_input: MergeInput) -> BaseMerge:
        snapshot, workspace = merge_input.snapshot, merge_input.workspace
        base_branch = snapshot.project.repository.default_branch
        try:
            merge = await self._git.commit_merge(workspace, base_branch, merge_input.files)
            await self._record_merge(merge_input, merge)
        except GitError as error:
            raise ApplicationError(Redactor().text(str(error))) from None
        return merge

    async def _record_merge(self, step: StepInput, merge: BaseMerge) -> None:
        if merge.status != "merged":
            return
        checkpoint = await self._git.checkpoint_merge(
            step.workspace.model_copy(update={"base": merge.base})
        )
        if checkpoint is not None:
            await self._emit_checkpoint(step, checkpoint, "update")

    async def _run_command(
        self, step: StepInput, shell: Shell, command: str, step_name: str
    ) -> tuple[bool, str]:
        result = await shell(["sh", "-c", command], None, COMMAND_TIMEOUT)
        output = (result.stdout + result.stderr)[-3000:]
        entry = f"$ {command}\nexit {result.exit_code}\n{output}"
        await self._emit(
            step, "validation", f"{command} → exit {result.exit_code}", step_name=step_name
        )
        return result.ok, entry

    @activity.defn(name="validate")
    @_recoverable(IMPLEMENTER)
    async def validate(self, step: StepInput) -> Validation:
        commands = step.snapshot.project.validation.commands
        reports, passed = [], True
        async with (
            _Pulse(self._heartbeat_every),
            self._sandbox(step, IMPLEMENTER, "validate") as (_, shell),
        ):
            for command in commands:
                ok, entry = await self._run_command(step, shell, command, "validate")
                passed &= ok
                reports.append(entry)
        return Validation(passed=passed, report="\n\n".join(reports) or "no validation commands")

    @activity.defn(name="task_base")
    @_recoverable(IMPLEMENTER)
    async def task_base(self, step: StepInput) -> str:
        return await self._git.last_checkpoint(step.workspace)

    @activity.defn(name="test_task")
    @_recoverable(IMPLEMENTER)
    async def run_task_test(self, task_input: TaskInput) -> Validation:
        async with (
            _Pulse(self._heartbeat_every),
            self._sandbox(task_input, IMPLEMENTER, "validate") as (_, shell),
        ):
            passed, report = await self._run_command(
                task_input, shell, task_input.task.test, task_input.task.id
            )
        return Validation(passed=passed, report=Redactor().text(report))

    @activity.defn(name="check_task")
    @_recoverable(REVIEWER)
    async def check_task(self, check_input: CheckInput) -> TaskCheck:
        diff = await self._git.diff(check_input.workspace, check_input.base)
        prompt = checker_prompt(
            check_input.snapshot,
            check_input.task,
            diff,
            check_input.test,
            check_input.loop,
            check_input.guidance,
            can_take_over=TAKEOVER in check_input.snapshot.roles,
        )
        name = f"check-{check_input.task.id}"
        return await self._agent(
            check_input,
            REVIEWER,
            name,
            prompt,
            parse_check,
            state_key=f"{name}-{check_input.attempt}",
        )

    @activity.defn(name="replan")
    @_recoverable(PLANNER)
    async def replan(self, replan_input: ReplanInput) -> Plan:
        prompt = replanner_prompt(
            replan_input.snapshot,
            replan_input.finished,
            replan_input.remaining,
            replan_input.check,
            replan_input.guidance,
        )
        return await self._agent(
            replan_input,
            PLANNER,
            "plan",
            prompt,
            partial(parse_plan, first=replan_input.first),
            state_key=f"replan-{replan_input.first}",
        )

    @activity.defn(name="review")
    @_recoverable(REVIEWER)
    async def review(self, review_input: ReviewInput) -> Review:
        commit = await self._git.last_checkpoint(review_input.workspace)
        previous = review_input.previous
        since = (
            await self._git.diff(review_input.workspace, previous.commit)
            if previous and previous.commit
            else ""
        )
        diff = await self._git.diff(review_input.workspace)
        prompt = reviewer_prompt(
            review_input.snapshot,
            diff,
            review_input.validation,
            review_input.guidance,
            previous=previous,
            since=since,
            resolved=review_input.resolved,
        )
        review = await self._agent(review_input, REVIEWER, "review", prompt, parse_review)
        repeats = review.repeats if previous and previous.issues and not review.approved else ()
        review = review.model_copy(update={"commit": commit, "repeats": repeats})
        verdict = "approved" if review.approved else "changes requested"
        await self._emit(
            review_input,
            "review",
            f"{verdict}: {review.summary}",
            role=REVIEWER,
            data={"issues": list(review.issues), "repeats": list(review.repeats)},
        )
        return review

    async def _commit(self, step: StepInput) -> str | None:
        snapshot, workspace = step.snapshot, step.workspace
        change = _change(step)
        message = Redactor().text(f"{change.latest}\n\n{snapshot.run.objective.strip()}")
        # record the finished work on the private ref too, so a run that continues this one
        # starts from these exact files even when nothing was published
        try:
            await self._git.checkpoint(workspace, message)
        except GitError as error:
            activity.logger.warning("checkpoint before publish failed: %s", error)
        if snapshot.publishes_checkpoints:
            await self._git.advance_to_checkpoint(workspace)
        return await self._git.commit(workspace, message) or await self._git.unpublished(workspace)

    async def _publish(self, step: StepInput, *, pull_request: bool, reuse: bool) -> Publication:
        snapshot, workspace = step.snapshot, step.workspace
        commit = await self._commit(step)
        if commit is None:
            return Publication(branch=workspace.branch, commit=commit, pushed=False)
        repository = snapshot.project.repository
        env = access_env(repository, self._secrets)
        await self._git.with_env(env).push(workspace)
        if not pull_request:
            return Publication(branch=workspace.branch, commit=commit, pushed=True)
        try:
            url = await find_change_request(repository, workspace, env) if reuse else None
        except GitError as error:
            # the push landed; do not open a duplicate change request over an unknown state
            redacted = Redactor().text(str(error))
            reason = (
                f"pushed {workspace.branch}, but the existing change request "
                f"could not be found: {redacted}"
            )
            await self._emit(step, "publication", reason)
            return Publication(branch=workspace.branch, commit=commit, pushed=True, error=redacted)
        if url is None:
            change = _change(step)
            try:
                url = await open_pull_request(
                    repository,
                    workspace,
                    Redactor().text(change.title),
                    Redactor().text(change_body(change)),
                    draft=snapshot.run.publication.mode != "MergeRequest",
                    env=env,
                )
            except GitError as error:
                redacted = Redactor().text(str(error))
                reason = (
                    f"pushed {workspace.branch}, but the change request was not opened: {redacted}"
                )
                await self._emit(step, "publication", reason)
                return Publication(
                    branch=workspace.branch, commit=commit, pushed=True, error=redacted
                )
        return Publication(branch=workspace.branch, commit=commit, pushed=True, url=url)

    @activity.defn(name="publish")
    async def publish(self, step: StepInput) -> Publication:
        snapshot, workspace = step.snapshot, step.workspace
        if snapshot.run.publication.mode == "None":
            commit = await self._commit(step)
            return Publication(branch=workspace.branch, commit=commit, pushed=False)
        return await self._publish(
            step,
            pull_request=snapshot.approvals.pull_request != "OnRequest",
            reuse=snapshot.continuation is not None or snapshot.run.branch is not None,
        )

    @activity.defn(name="publish_on_request")
    async def publish_on_request(self, request: PublishInput) -> Publication:
        workspace = request.workspace
        if not (Path(workspace.path).is_dir() and Path(workspace.git_dir).is_dir()):
            message = f"the workspace of run {request.snapshot.uid} is no longer on the worker"
            raise ApplicationError(message, type=WORKSPACE_GONE, non_retryable=True)
        try:
            publication = await self._publish(
                request, pull_request=request.pull_request, reuse=True
            )
        except GitError as error:
            message = Redactor().text(str(error))
            raise ApplicationError(message, type=PUBLISH_FAILED, non_retryable=True) from None
        if publication.pushed and not publication.error:
            await self._emit(request, "publication", publication.url or publication.branch)
        return publication

    @activity.defn(name="finish")
    async def finish(self, finish_input: FinishInput) -> Closing:
        snapshot, workspace = finish_input.snapshot, finish_input.workspace
        await self._commit(finish_input)
        files = await self._git.changes(workspace)
        message = closing_message(
            finish_input.summary,
            files,
            workspace.branch,
            snapshot.project.repository.provider,
            snapshot.approvals.pull_request != "Denied",
            already_pushed=await self._git.branch_pushed(workspace),
        )
        return Closing(message=message, files=files)

    async def _agent[T](
        self,
        step: StepInput,
        role_name: str,
        step_name: str,
        prompt: str,
        parse: Callable[[str], T],
        *,
        state_key: str | None = None,
        watchdog: ProgressWatchdog | None = None,
    ) -> T:
        role = step.snapshot.roles.get(role_name)
        if role is None:
            message = f"role {role_name} not in profile"
            raise AgentFailure(FailureKind.INFRASTRUCTURE, message, retryable=False)
        runtime = self._runtimes.get(role.runtime.adapter)
        if runtime is None:
            message = f"unknown runtime adapter {role.runtime.adapter}"
            raise AgentFailure(FailureKind.INFRASTRUCTURE, message, retryable=False)
        previous = _previous_attempt()
        marker = _state_dir(step.workspace, state_key or step_name) / SESSION_MARKER
        if state_key is not None and not previous and not step.steered:
            marker.unlink(missing_ok=True)
        saved = _read_session(marker) if previous or step.steered else None
        session = previous.get("session") or saved or step.resume
        if previous and "failure" not in previous:
            await self._announce_lost_attempt(step, role_name, step_name, session)
        async with (
            _Pulse(self._heartbeat_every, session, previous) as pulse,
            self._model_access(step, role) as (endpoint, token, traffic),
            self._sandbox(
                step,
                role_name,
                step_name,
                token,
                state_key=state_key,
                attachments=self._attachments.directory(step.snapshot.uid)
                if self._attachments is not None
                else None,
            ) as (sandbox, shell),
        ):
            mask = Redactor().with_secrets(token) if token else Redactor()
            liveness = Liveness(traffic)
            liveness.session = session
            narrate = partial(self._narrate, step, role_name, step_name)
            pulse.narrate(liveness, self._quiet_notice, narrate)
            relay = partial(self._relay, step, role_name, step_name, mask, pulse)
            if watchdog:

                async def on_activity(item: AgentActivity) -> None:
                    await relay(item)
                    watchdog.observe(item)

            else:
                on_activity = relay
            request = AgentRequest(
                role=role_name,
                prompt=self._with_attachments_note(
                    _attempt_prompt(prompt, previous, session, step), step, role_name, role, sandbox
                ),
                read_only=role_name not in (IMPLEMENTER, TAKEOVER),
                model=role.model,
                provider=role.provider,
                endpoint=endpoint,
                token=token,
                timeout=role.timeout or AGENT_TIMEOUT,
                session_id=session,
                liveness=liveness,
                on_session=partial(_remember_session, pulse, marker),
                on_activity=on_activity,
            )
            try:
                stall = role.stall_timeout or STALL_TIMEOUT
                call = runtime.run(request, sandbox, shell)
                if watchdog:
                    call = unless_looping(call, watchdog)
                reply = await watched(call, liveness, stall)
                if reply.usage:
                    await self._record_usage(step, role, role_name, step_name, reply.usage)
                if not reply.text.strip():
                    message = "agent produced no reply"
                    raise RuntimeFailure(message, FailureKind.EMPTY_REPLY, session_id=pulse.session)
                return parse(mask.text(reply.text))
            except Looping as loop:
                raise Looping(mask.text(loop.evidence)) from None
            except Exception as error:
                failure = classify(error, pulse.session).masked(mask)
                failure.step = step_name
                if activity.in_activity() and activity.is_worker_shutdown():
                    failure.kind = FailureKind.INFRASTRUCTURE
                    failure.message = f"worker shut down mid-step ({failure.message})"
                    failure.retryable = True
                if session and failure.kind is FailureKind.RUNTIME_CRASH and not liveness.heard:
                    failure.session = pulse.session = None
                    marker.unlink(missing_ok=True)
                raise pulse.fail(failure) from None

    @asynccontextmanager
    async def _model_access(
        self, step: StepInput, role: ResolvedRole
    ) -> AsyncIterator[tuple[str, str | None, Traffic | None]]:
        if role.provider.subscription:
            # Claude Code signs in with the subscription token itself; it never goes through
            # the proxy, so the sandbox holds the token for the step and the state is scrubbed.
            credentials = role.provider.credentials
            token = self._secrets.resolve(credentials.secret_ref) if credentials else None
            if not token:
                message = f"model provider {role.provider_name} has no token on the worker"
                raise ApplicationError(message, non_retryable=True)
            yield "", token, None
            return
        if self._gateway is None:
            if role.provider.credentials:
                message = f"model provider {role.provider_name} needs the model proxy"
                raise ApplicationError(message, non_retryable=True)
            yield role.provider.endpoint, None, None
            return
        lease = self._gateway.lease(step.snapshot.uid, role.provider_name, role.provider)
        async with AsyncExitStack() as stack:
            try:
                access = await stack.enter_async_context(lease)
            except GatewayError as error:
                raise ApplicationError(str(error), non_retryable=True) from error
            yield access.base_url, access.token, access.traffic

    async def _record_usage(
        self, step: StepInput, role: ResolvedRole, role_name: str, step_name: str, usage: AgentUsage
    ) -> None:
        data = {
            "model": role.model_name,
            "inputTokens": usage.input,
            "outputTokens": usage.output,
            "cacheReadTokens": usage.cache_read,
            "cacheWriteTokens": usage.cache_write,
        }
        message = f"{role.model_name}: {usage.input} tokens in, {usage.output} out"
        await self._emit(step, "usage", message, role_name, step_name, data)

    async def _relay(
        self,
        step: StepInput,
        role: str,
        step_name: str,
        mask: Redactor,
        pulse: "_Pulse",
        item: AgentActivity,
    ) -> None:
        if message := mask.text(item.message).strip():
            pulse.detail = f"{role}/{step_name}: {message}"[:200]
            if item.kind == "text":
                pulse.heard(message)
            data = mask.data(item.data) if item.data else None
            await self._emit(step, f"agent.{item.kind}", message, role, step_name, data)

    async def _narrate(self, step: StepInput, role: str, step_name: str, state: str) -> None:
        await self._emit(
            step, "agent.thinking", f"{role} is still working: {state}", role, step_name
        )

    async def _announce_lost_attempt(
        self, step: StepInput, role: str, step_name: str, session: str | None
    ) -> None:
        attempt = activity.info().attempt
        action = "resuming the session" if session else "retrying"
        message = (
            "the previous attempt was lost (worker stopped or unreachable) "
            f"[{FailureKind.INFRASTRUCTURE}]; {action} (attempt {attempt})"
        )
        await self._emit(
            step,
            "agent.retrying",
            message,
            role,
            step_name,
            data={
                "failure": FailureKind.INFRASTRUCTURE.value,
                "attempt": attempt - 1,
                "retryable": True,
                "resumed": bool(session),
                "lost": True,
            },
        )

    async def _report(self, step: StepInput, role: str, failure: AgentFailure) -> None:
        info = activity.info() if activity.in_activity() else None
        attempt = info.attempt if info else 1
        policy = info.retry_policy if info else None
        limit = policy.maximum_attempts if policy else 0
        again = failure.retryable and (limit == 0 or attempt < limit)
        if again:
            action = "resuming the session" if failure.session else "retrying"
            of = f"/{limit}" if limit else ""
            outcome = f"{action} (attempt {attempt + 1}{of})"
        else:
            outcome = f"giving up after {attempt} attempt{'s' if attempt > 1 else ''}"
        await self._emit(
            step,
            "agent.retrying" if again else "agent.failed",
            f"{failure.message} [{failure.kind}]; {outcome}",
            role,
            failure.step or (info.activity_type if info else None),
            data={
                "failure": failure.kind.value,
                "attempt": attempt,
                "maxAttempts": limit,
                "retryable": failure.retryable,
                "resumed": bool(again and failure.session),
                "diagnostic": failure.diagnostic,
            },
        )

    async def _emit(
        self,
        step: StepInput,
        kind: EventKind,
        message: str,
        role: str | None = None,
        step_name: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        await self._events.emit(
            RunEvent(
                run=step.snapshot.uid,
                at=datetime.now(UTC),
                kind=kind,
                message=message,
                role=role,
                step=step_name,
                data=data or {},
            )
        )

    def _with_attachments_note(
        self, prompt: str, step: StepInput, role_name: str, role: ResolvedRole, sandbox: Sandbox
    ) -> str:
        if self._attachments is None or sandbox.attachments is None:
            return prompt
        files = tuple(path.name for path in self._attachments.paths(step.snapshot.uid))
        requested = tuple(
            attachment.file for attachment in (*step.snapshot.attachments, *step.attachments)
        )
        if role_name in (IMPLEMENTER, TAKEOVER) and not role.model.vision:
            steered = {attachment.file for attachment in step.attachments}
            files = tuple(file for file in files if file in steered)
        note = attachments_note(
            role_name, sandbox.attachments, files, frozenset(requested), role.model.vision
        )
        return f"{prompt}\n\n{note}" if note else prompt

    @asynccontextmanager
    async def _sandbox(
        self,
        step: StepInput,
        role_name: str,
        step_name: str,
        secret: str | None = None,
        *,
        state_key: str | None = None,
        attachments: Path | None = None,
    ) -> AsyncIterator[tuple[Sandbox, Shell]]:
        role = step.snapshot.roles[role_name]
        state = (
            None if step_name == "validate" else _state_dir(step.workspace, state_key or step_name)
        )
        if state:
            state.mkdir(parents=True, exist_ok=True)
        request = SandboxRequest(
            template=role.runtime.execution.sandbox_template_ref.name,
            run=step.snapshot.uid,
            step=step_name,
            workspace=step.workspace.path,
            read_only_paths=(step.workspace.git_dir,),
            state_path=str(state) if state else None,
            attachments_path=str(attachments) if attachments else None,
        )
        sandbox = await self._sandboxes.claim(request)
        try:
            yield sandbox, partial(self._sandboxes.exec, sandbox)
        finally:
            await self._sandboxes.release(sandbox)
            if state and secret:
                scrub_state(state, secret)


class _Pulse:
    def __init__(
        self, every: timedelta, session: str | None = None, previous: dict[str, Any] | None = None
    ) -> None:
        self._every = every.total_seconds()
        self._task: asyncio.Task[None] | None = None
        self._liveness: Liveness | None = None
        self._quiet = 0.0
        self._told = 0.0
        self._narrator: Callable[[str], Awaitable[None]] | None = None
        self._invalid = int((previous or {}).get("invalid", 0))
        self._failure: dict[str, Any] = {}
        self.session = session
        self.partial = str((previous or {}).get("partial", ""))
        self.detail = ""

    async def __aenter__(self) -> "_Pulse":
        if activity.in_activity():
            self._task = asyncio.create_task(self._beat())
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._task:
            self._task.cancel()

    def narrate(
        self, liveness: Liveness, quiet: timedelta, narrator: Callable[[str], Awaitable[None]]
    ) -> None:
        self._liveness, self._quiet, self._narrator = liveness, quiet.total_seconds(), narrator

    def remember(self, session: str) -> None:
        self.session = session
        if self._liveness:
            self._liveness.session = session
        self._send()

    def heard(self, text: str) -> None:
        self.partial = f"{self.partial}\n{text}"[-PARTIAL_LIMIT:]

    def fail(self, failure: AgentFailure) -> AgentFailure:
        invalid = failure.kind is FailureKind.INVALID_REPLY
        self._invalid = self._invalid + 1 if invalid else 0
        if self._invalid >= INVALID_REPLY_LIMIT:
            failure.retryable = False
        self._failure = {
            "failure": failure.kind.value,
            "error": failure.message,
            "invalid": self._invalid,
        }
        self._send()
        return failure

    def _send(self) -> None:
        if activity.in_activity():
            details = {
                "detail": self.detail,
                "session": self.session,
                "partial": self.partial,
                **self._failure,
            }
            activity.heartbeat(details)

    async def _beat(self) -> None:
        while True:
            self._send()
            await self._tell()
            await asyncio.sleep(self._every)

    async def _tell(self) -> None:
        liveness, narrator = self._liveness, self._narrator
        if liveness is None or narrator is None or liveness.quiet() < self._quiet:
            return
        if time.monotonic() - self._told < self._quiet:
            return
        self._told = time.monotonic()
        with suppress(Exception):
            await narrator(liveness.describe())


def _previous_attempt() -> dict[str, Any]:
    if not activity.in_activity() or activity.info().attempt < 2:
        return {}
    details = activity.info().heartbeat_details
    last = details[-1] if details else None
    return last if isinstance(last, dict) else {"invalid": activity.info().attempt - 1}


def _attempt_prompt(
    prompt: str, previous: dict[str, Any], session: str | None, step: StepInput
) -> str:
    if session and step.steered and not previous:
        return steered_prompt(step.guidance)
    if session:
        invalid = previous.get("failure") == FailureKind.INVALID_REPLY
        return continuation_prompt(step.guidance, previous.get("error") if invalid else None)
    if partial_reply := previous.get("partial"):
        return resumed_prompt(prompt, partial_reply)
    return prompt


def _read_session(marker: Path) -> str | None:
    try:
        saved = marker.read_text(errors="replace").strip()
    except OSError:
        return None
    return saved if _SESSION_ID.fullmatch(saved) else None


def _remember_session(pulse: "_Pulse", marker: Path, session: str) -> None:
    pulse.remember(session)
    with suppress(OSError):
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(session)


def _state_dir(workspace: Workspace, step_name: str) -> Path:
    path = Path(workspace.path)
    return path.with_name(f"{path.name}.state") / step_name


def _route_state_key(client_message_id: str | None) -> str:
    if not client_message_id:
        return "route"
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", client_message_id).strip("_")[:64]
    return f"route-{safe}" if safe else "route"

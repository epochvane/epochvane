import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

from temporalio import activity
from temporalio.exceptions import ApplicationError

from epochvane.agents import (
    Plan,
    Review,
    TaskResult,
    Validation,
    implementer_prompt,
    parse_plan,
    parse_review,
    planner_prompt,
    reviewer_prompt,
)
from epochvane.events import EventKind, EventSink, Redactor, RunEvent
from epochvane.models import GatewayError, ModelGateway
from epochvane.resolution import PLANNER, ResolvedRole, RunSnapshot
from epochvane.runtimes import AgentActivity, AgentRequest, RuntimeAdapter, Shell
from epochvane.sandboxes import Sandbox, SandboxProvider, SandboxRequest
from epochvane.scm import Git, GitError, LegacyWorkspaceError, Workspace, open_pull_request

from .contract import Publication, ReviewInput, StepInput, TaskInput

IMPLEMENTER = "implementer"
REVIEWER = "reviewer"
AGENT_TIMEOUT = timedelta(minutes=45)
COMMAND_TIMEOUT = timedelta(minutes=10)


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
    ) -> None:
        self._heartbeat_every = heartbeat_every
        self._events = events
        self._runtimes = runtimes
        self._sandboxes = sandboxes
        self._gateway = gateway
        self._workspaces = workspaces
        self._git = git or Git()

    @activity.defn(name="emit")
    async def emit(self, event: RunEvent) -> None:
        await self._events.emit(event)

    @activity.defn(name="prepare_workspace")
    async def prepare_workspace(self, snapshot: RunSnapshot) -> Workspace:
        repository = snapshot.project.repository
        try:
            return await self._git.clone(
                repository.url,
                repository.default_branch,
                snapshot.branch,
                self._workspaces / snapshot.uid,
            )
        except LegacyWorkspaceError as error:
            raise ApplicationError(str(error), non_retryable=True) from error

    @activity.defn(name="plan")
    async def plan(self, step: StepInput) -> Plan:
        prompt = planner_prompt(step.snapshot, step.guidance)
        reply = await self._agent(step, PLANNER, "plan", prompt)
        return _parsed(parse_plan, reply)

    @activity.defn(name="implement")
    async def implement(self, task_input: TaskInput) -> TaskResult:
        task = task_input.task
        prompt = implementer_prompt(task_input.snapshot, task, task_input.guidance)
        reply = await self._agent(task_input, IMPLEMENTER, task.id, prompt)
        return TaskResult(task_id=task.id, summary=reply[-1000:])

    @activity.defn(name="validate")
    async def validate(self, step: StepInput) -> Validation:
        commands = step.snapshot.project.validation.commands
        reports, passed = [], True
        async with (
            _Pulse(self._heartbeat_every),
            self._sandbox(step, IMPLEMENTER, "validate") as (_, shell),
        ):
            for command in commands:
                result = await shell(["sh", "-c", command], None, COMMAND_TIMEOUT)
                passed &= result.ok
                output = (result.stdout + result.stderr)[-3000:]
                reports.append(f"$ {command}\nexit {result.exit_code}\n{output}")
                await self._emit(
                    step, "validation", f"{command} → exit {result.exit_code}", step_name="validate"
                )
        return Validation(passed=passed, report="\n\n".join(reports) or "no validation commands")

    @activity.defn(name="review")
    async def review(self, review_input: ReviewInput) -> Review:
        diff = await self._git.diff(review_input.workspace)
        prompt = reviewer_prompt(
            review_input.snapshot, diff, review_input.validation, review_input.guidance
        )
        reply = await self._agent(review_input, REVIEWER, "review", prompt)
        review = _parsed(parse_review, reply)
        verdict = "approved" if review.approved else "changes requested"
        await self._emit(review_input, "review", f"{verdict}: {review.summary}", role=REVIEWER)
        return review

    @activity.defn(name="publish")
    async def publish(self, step: StepInput) -> Publication:
        snapshot, workspace = step.snapshot, step.workspace
        title = f"epochvane: {snapshot.run_name}"
        message = f"{title}\n\n{snapshot.run.objective.strip()}"
        commit = await self._git.commit(workspace, message) or await self._git.unpublished(
            workspace
        )
        mode = snapshot.run.publication.mode
        if commit is None or mode == "None":
            return Publication(branch=workspace.branch, commit=commit, pushed=False)
        await self._git.push(workspace)
        try:
            url = await open_pull_request(
                snapshot.project.repository,
                workspace,
                title,
                snapshot.run.objective,
                draft=mode == "DraftMergeRequest",
            )
        except GitError as error:
            reason = f"pushed {workspace.branch}, but the change request was not opened: {error}"
            await self._emit(step, "publication", reason)
            return Publication(
                branch=workspace.branch, commit=commit, pushed=True, error=str(error)
            )
        return Publication(branch=workspace.branch, commit=commit, pushed=True, url=url)

    async def _agent(self, step: StepInput, role_name: str, step_name: str, prompt: str) -> str:
        role = step.snapshot.roles.get(role_name)
        if role is None:
            raise ApplicationError(f"role {role_name} not in profile", non_retryable=True)
        runtime = self._runtimes.get(role.runtime.adapter)
        if runtime is None:
            message = f"unknown runtime adapter {role.runtime.adapter}"
            raise ApplicationError(message, non_retryable=True)
        async with (
            _Pulse(self._heartbeat_every) as pulse,
            self._model_access(step, role) as (endpoint, token),
            self._sandbox(step, role_name, step_name) as (sandbox, shell),
        ):
            mask = Redactor().with_secrets(token) if token else Redactor()
            request = AgentRequest(
                role=role_name,
                prompt=prompt,
                read_only=role_name != IMPLEMENTER,
                model=role.model,
                provider=role.provider,
                endpoint=endpoint,
                token=token,
                timeout=AGENT_TIMEOUT,
                on_activity=partial(self._relay, step, role_name, step_name, mask, pulse),
            )
            return mask.text((await runtime.run(request, sandbox, shell)).text)

    @asynccontextmanager
    async def _model_access(
        self, step: StepInput, role: ResolvedRole
    ) -> AsyncIterator[tuple[str, str | None]]:
        if self._gateway is None:
            if role.provider.credentials:
                message = f"model provider {role.provider_name} needs the model proxy"
                raise ApplicationError(message, non_retryable=True)
            yield role.provider.endpoint, None
            return
        lease = self._gateway.lease(step.snapshot.uid, role.provider_name, role.provider)
        async with AsyncExitStack() as stack:
            try:
                access = await stack.enter_async_context(lease)
            except GatewayError as error:
                raise ApplicationError(str(error), non_retryable=True) from error
            yield access.base_url, access.token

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
            await self._emit(step, f"agent.{item.kind}", message, role, step_name)

    async def _emit(
        self,
        step: StepInput,
        kind: EventKind,
        message: str,
        role: str | None = None,
        step_name: str | None = None,
    ) -> None:
        await self._events.emit(
            RunEvent(
                run=step.snapshot.uid,
                at=datetime.now(UTC),
                kind=kind,
                message=message,
                role=role,
                step=step_name,
            )
        )

    @asynccontextmanager
    async def _sandbox(
        self, step: StepInput, role_name: str, step_name: str
    ) -> AsyncIterator[tuple[Sandbox, Shell]]:
        role = step.snapshot.roles[role_name]
        request = SandboxRequest(
            template=role.runtime.execution.sandbox_template_ref.name,
            run=step.snapshot.uid,
            step=step_name,
            workspace=step.workspace.path,
            read_only_paths=(step.workspace.git_dir,),
        )
        sandbox = await self._sandboxes.claim(request)
        try:
            yield sandbox, partial(self._sandboxes.exec, sandbox)
        finally:
            await self._sandboxes.release(sandbox)


class _Pulse:
    def __init__(self, every: timedelta) -> None:
        self._every = every.total_seconds()
        self._task: asyncio.Task[None] | None = None
        self.detail = ""

    async def __aenter__(self) -> "_Pulse":
        if activity.in_activity():
            self._task = asyncio.create_task(self._beat())
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._task:
            self._task.cancel()

    async def _beat(self) -> None:
        while True:
            activity.heartbeat(self.detail)
            await asyncio.sleep(self._every)


def _parsed[T](parse: Callable[[str], T], reply: str) -> T:
    try:
        return parse(reply)
    except ValueError as error:
        raise ApplicationError(f"unparseable agent reply: {error}") from error

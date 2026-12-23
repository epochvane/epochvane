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
    TaskResult,
    Validation,
    continuation_prompt,
    implementer_prompt,
    parse_plan,
    parse_review,
    planner_prompt,
    resumed_prompt,
    reviewer_prompt,
    steered_prompt,
)
from epochvane.config.secrets import EnvSecretResolver, SecretResolver
from epochvane.events import EventKind, EventSink, Redactor, RunEvent
from epochvane.models import GatewayError, ModelGateway, Traffic
from epochvane.resolution import (
    IMPLEMENTER,
    PLANNER,
    REVIEWER,
    TAKEOVER,
    ResolvedRole,
    RunSnapshot,
)
from epochvane.runtimes import (
    AgentActivity,
    AgentRequest,
    FailureKind,
    Liveness,
    RuntimeAdapter,
    RuntimeFailure,
    Shell,
    scrub_state,
    watched,
)
from epochvane.sandboxes import Sandbox, SandboxProvider, SandboxRequest
from epochvane.scm import (
    ContinuationWorkspaceError,
    Git,
    GitError,
    LegacyWorkspaceError,
    Workspace,
    find_change_request,
    open_pull_request,
)

from .contract import Publication, ReviewInput, StepInput, TaskInput
from .failures import AgentFailure, classify

AGENT_TIMEOUT = timedelta(hours=24)
STALL_TIMEOUT = timedelta(minutes=30)
COMMAND_TIMEOUT = timedelta(minutes=10)
QUIET_NOTICE = timedelta(minutes=2)
PARTIAL_LIMIT = 2000
INVALID_REPLY_LIMIT = 3
SESSION_MARKER = ".epochvane-session"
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
    ) -> None:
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
            return await self._git.continue_from(
                repository.url, repository.default_branch, parent, self._workspaces / snapshot.uid
            )
        except (LegacyWorkspaceError, ContinuationWorkspaceError) as error:
            raise ApplicationError(str(error), non_retryable=True) from error

    @activity.defn(name="plan")
    @_recoverable(PLANNER)
    async def plan(self, step: StepInput) -> Plan:
        prompt = planner_prompt(step.snapshot, step.guidance)
        return await self._agent(step, PLANNER, "plan", prompt, parse_plan)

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

        done = await self._agent(task_input, role, task.id, prompt, result)
        await self._checkpoint(task_input, task.id, role)
        return done

    async def _checkpoint(self, step: StepInput, step_name: str, role: str = IMPLEMENTER) -> None:
        # a client can follow the changes from this; failing to record it never fails the task
        try:
            checkpoint = await self._git.checkpoint(
                step.workspace, f"epochvane: {step.snapshot.run_name} {step_name}"
            )
        except GitError as error:
            activity.logger.warning("checkpoint after %s failed: %s", step_name, error)
            return
        if checkpoint is None:
            return
        added = sum(f.added or 0 for f in checkpoint.files)
        removed = sum(f.removed or 0 for f in checkpoint.files)
        count = len(checkpoint.files)
        message = f"{count} file{'s' * (count != 1)} changed (+{added} -{removed})"
        data = checkpoint.model_dump(mode="json", by_alias=True)
        await self._emit(step, "checkpoint", message, role, step_name, data)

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
                result = await shell(["sh", "-c", command], None, COMMAND_TIMEOUT)
                passed &= result.ok
                output = (result.stdout + result.stderr)[-3000:]
                reports.append(f"$ {command}\nexit {result.exit_code}\n{output}")
                await self._emit(
                    step, "validation", f"{command} → exit {result.exit_code}", step_name="validate"
                )
        return Validation(passed=passed, report="\n\n".join(reports) or "no validation commands")

    @activity.defn(name="review")
    @_recoverable(REVIEWER)
    async def review(self, review_input: ReviewInput) -> Review:
        diff = await self._git.diff(review_input.workspace)
        prompt = reviewer_prompt(
            review_input.snapshot, diff, review_input.validation, review_input.guidance
        )
        review = await self._agent(review_input, REVIEWER, "review", prompt, parse_review)
        verdict = "approved" if review.approved else "changes requested"
        await self._emit(review_input, "review", f"{verdict}: {review.summary}", role=REVIEWER)
        return review

    @activity.defn(name="publish")
    async def publish(self, step: StepInput) -> Publication:
        snapshot, workspace = step.snapshot, step.workspace
        title = f"epochvane: {snapshot.run_name}"
        message = f"{title}\n\n{snapshot.run.objective.strip()}"
        # record the finished work on the private ref too, so a run that continues this one
        # starts from these exact files even when nothing was published
        try:
            await self._git.checkpoint(workspace, f"epochvane: {snapshot.run_name} publish")
        except GitError as error:
            activity.logger.warning("checkpoint before publish failed: %s", error)
        commit = await self._git.commit(workspace, message) or await self._git.unpublished(
            workspace
        )
        mode = snapshot.run.publication.mode
        if commit is None or mode == "None":
            return Publication(branch=workspace.branch, commit=commit, pushed=False)
        await self._git.push(workspace)
        repository = snapshot.project.repository
        try:
            url = (
                await find_change_request(repository, workspace)
                if snapshot.continuation is not None
                else None
            )
        except GitError as error:
            # the push landed; do not open a duplicate change request over an unknown state
            reason = (
                f"pushed {workspace.branch}, but the existing change request "
                f"could not be found: {error}"
            )
            await self._emit(step, "publication", reason)
            return Publication(
                branch=workspace.branch, commit=commit, pushed=True, error=str(error)
            )
        if url is None:
            try:
                url = await open_pull_request(
                    repository,
                    workspace,
                    title,
                    snapshot.run.objective,
                    draft=mode == "DraftMergeRequest",
                )
            except GitError as error:
                reason = (
                    f"pushed {workspace.branch}, but the change request was not opened: {error}"
                )
                await self._emit(step, "publication", reason)
                return Publication(
                    branch=workspace.branch, commit=commit, pushed=True, error=str(error)
                )
        return Publication(branch=workspace.branch, commit=commit, pushed=True, url=url)

    async def _agent[T](
        self,
        step: StepInput,
        role_name: str,
        step_name: str,
        prompt: str,
        parse: Callable[[str], T],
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
        marker = _state_dir(step.workspace, step_name) / SESSION_MARKER
        saved = _read_session(marker) if previous or step.steered else None
        session = previous.get("session") or saved or step.resume
        if previous and "failure" not in previous:
            await self._announce_lost_attempt(step, role_name, step_name, session)
        async with (
            _Pulse(self._heartbeat_every, session, previous) as pulse,
            self._model_access(step, role) as (endpoint, token, traffic),
            self._sandbox(step, role_name, step_name, token) as (sandbox, shell),
        ):
            mask = Redactor().with_secrets(token) if token else Redactor()
            liveness = Liveness(traffic)
            liveness.session = session
            narrate = partial(self._narrate, step, role_name, step_name)
            pulse.narrate(liveness, self._quiet_notice, narrate)
            request = AgentRequest(
                role=role_name,
                prompt=_attempt_prompt(prompt, previous, session, step),
                read_only=role_name not in (IMPLEMENTER, TAKEOVER),
                model=role.model,
                provider=role.provider,
                endpoint=endpoint,
                token=token,
                timeout=role.timeout or AGENT_TIMEOUT,
                session_id=session,
                liveness=liveness,
                on_session=partial(_remember_session, pulse, marker),
                on_activity=partial(self._relay, step, role_name, step_name, mask, pulse),
            )
            try:
                stall = role.stall_timeout or STALL_TIMEOUT
                reply = await watched(runtime.run(request, sandbox, shell), liveness, stall)
                if not reply.text.strip():
                    message = "agent produced no reply"
                    raise RuntimeFailure(message, FailureKind.EMPTY_REPLY, session_id=pulse.session)
                return parse(mask.text(reply.text))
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

    @asynccontextmanager
    async def _sandbox(
        self, step: StepInput, role_name: str, step_name: str, secret: str | None = None
    ) -> AsyncIterator[tuple[Sandbox, Shell]]:
        role = step.snapshot.roles[role_name]
        state = None if step_name == "validate" else _state_dir(step.workspace, step_name)
        if state:
            state.mkdir(parents=True, exist_ok=True)
        request = SandboxRequest(
            template=role.runtime.execution.sandbox_template_ref.name,
            run=step.snapshot.uid,
            step=step_name,
            workspace=step.workspace.path,
            read_only_paths=(step.workspace.git_dir,),
            state_path=str(state) if state else None,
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

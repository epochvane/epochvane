import errno
from datetime import timedelta
from typing import Any

from temporalio.exceptions import ActivityError, ApplicationError, TimeoutError, TimeoutType

from epochvane.agents import ReplyFormatError
from epochvane.events import Redactor
from epochvane.models import GatewayError
from epochvane.runtimes import FailureKind, RuntimeFailure
from epochvane.sandboxes import SandboxError
from epochvane.scm import GitError

from .contract import Failure

ERROR_TYPE = "epochvane."
DIAGNOSTIC_LIMIT = 4000


class AgentFailure(Exception):
    def __init__(
        self,
        kind: FailureKind,
        message: str,
        *,
        retryable: bool = True,
        diagnostic: str = "",
        session: str | None = None,
        step: str | None = None,
        retry_after: timedelta | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retryable = retryable
        self.diagnostic = diagnostic
        self.session = session
        self.step = step
        self.retry_after = retry_after

    def masked(self, mask: Redactor) -> "AgentFailure":
        return AgentFailure(
            self.kind,
            mask.text(self.message),
            retryable=self.retryable,
            diagnostic=mask.text(self.diagnostic)[-DIAGNOSTIC_LIMIT:],
            session=self.session,
            step=self.step,
            retry_after=self.retry_after,
        )

    def application_error(self) -> ApplicationError:
        details = {"diagnostic": self.diagnostic, "session": self.session}
        return ApplicationError(
            self.message,
            details,
            type=f"{ERROR_TYPE}{self.kind}",
            non_retryable=not self.retryable,
            next_retry_delay=self.retry_after,
        )


def classify(error: BaseException, session: str | None = None) -> AgentFailure:
    match error:
        case AgentFailure():
            return error
        case RuntimeFailure():
            return AgentFailure(
                error.kind,
                str(error),
                retryable=error.retryable,
                diagnostic=error.diagnostic,
                session=error.session_id or session,
                retry_after=error.retry_after,
            )
        case ReplyFormatError():
            return AgentFailure(
                FailureKind.INVALID_REPLY, f"unparseable agent reply: {error}", session=session
            )
        case GatewayError():
            return AgentFailure(FailureKind.INFRASTRUCTURE, str(error), retryable=False)
        case ApplicationError():
            retryable = not error.non_retryable
            return AgentFailure(FailureKind.INFRASTRUCTURE, str(error), retryable=retryable)
        case OSError(errno=errno.E2BIG):
            # deterministic: every retry would build the same oversized command line
            message = f"{type(error).__name__}: {error}"
            return AgentFailure(FailureKind.INFRASTRUCTURE, message, retryable=False)
        case SandboxError() | GitError() | OSError():
            return AgentFailure(FailureKind.INFRASTRUCTURE, f"{type(error).__name__}: {error}")
    message = f"{type(error).__name__}: {error}"
    return AgentFailure(FailureKind.RUNTIME_CRASH, message, retryable=False, session=session)


def failure_of(error: ActivityError, step: str, role: str | None, model: str | None) -> Failure:
    cause = error.cause
    kind, diagnostic, session = FailureKind.RUNTIME_CRASH, "", None
    if isinstance(cause, ApplicationError) and (cause.type or "").startswith(ERROR_TYPE):
        kind = _kind(cause.type.removeprefix(ERROR_TYPE))
        details = _details(cause.details)
        diagnostic, session = str(details.get("diagnostic") or ""), details.get("session")
    elif isinstance(cause, TimeoutError):
        heartbeat = cause.type is TimeoutType.HEARTBEAT
        kind = FailureKind.INFRASTRUCTURE if heartbeat else FailureKind.TIMEOUT
        session = _details(cause.last_heartbeat_details).get("session")
    return Failure(
        kind=kind,
        step=step,
        role=role,
        model=model,
        message=cause.message if cause is not None else str(error),
        diagnostic=diagnostic,
        session=session if isinstance(session, str) else None,
    )


def _kind(value: str) -> FailureKind:
    try:
        return FailureKind(value)
    except ValueError:
        return FailureKind.RUNTIME_CRASH


def _details(values: Any) -> dict[str, Any]:
    first = values[0] if values else None
    return first if isinstance(first, dict) else {}

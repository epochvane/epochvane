import pytest
from temporalio.api.enums.v1 import RetryState
from temporalio.exceptions import ActivityError, ApplicationError, TimeoutError, TimeoutType

from epochvane.agents import ReplyFormatError
from epochvane.events import Redactor
from epochvane.models import GatewayError
from epochvane.orchestration.failures import AgentFailure, classify, failure_of
from epochvane.runtimes import FailureKind, RuntimeFailure
from epochvane.sandboxes import SandboxError
from epochvane.scm import GitError


@pytest.mark.parametrize(
    ("error", "kind", "retryable"),
    [
        (RuntimeFailure("stalled", FailureKind.TIMEOUT), FailureKind.TIMEOUT, True),
        (RuntimeFailure("no reply", FailureKind.EMPTY_REPLY), FailureKind.EMPTY_REPLY, True),
        (
            RuntimeFailure("403", FailureKind.MODEL_ERROR, retryable=False),
            FailureKind.MODEL_ERROR,
            False,
        ),
        (RuntimeFailure("exit 1"), FailureKind.RUNTIME_CRASH, True),
        (ReplyFormatError("no JSON"), FailureKind.INVALID_REPLY, True),
        (SandboxError("docker run failed"), FailureKind.INFRASTRUCTURE, True),
        (GitError("diff failed"), FailureKind.INFRASTRUCTURE, True),
        (OSError("disk full"), FailureKind.INFRASTRUCTURE, True),
        (OSError(7, "Argument list too long"), FailureKind.INFRASTRUCTURE, False),
        (GatewayError("bad endpoint"), FailureKind.INFRASTRUCTURE, False),
        (
            ApplicationError("needs the model proxy", non_retryable=True),
            FailureKind.INFRASTRUCTURE,
            False,
        ),
        (KeyError("bug"), FailureKind.RUNTIME_CRASH, False),
    ],
)
def test_classification(error, kind, retryable):
    failure = classify(error, session="ses_1")
    assert (failure.kind, failure.retryable) == (kind, retryable)


def test_failures_become_typed_application_errors():
    failure = AgentFailure(
        FailureKind.TIMEOUT, "stalled", diagnostic="stderr: x", session="ses_1"
    ).application_error()
    assert failure.type == "epochvane.timeout"
    assert not failure.non_retryable
    assert failure.details == ({"diagnostic": "stderr: x", "session": "ses_1"},)


def test_masking_redacts_message_and_diagnostic():
    token = "epv_secret-run-token"
    failure = AgentFailure(
        FailureKind.RUNTIME_CRASH, f"failed with {token}", diagnostic=f"apiKey: {token}"
    ).masked(Redactor().with_secrets(token))
    assert token not in failure.message + failure.diagnostic
    assert "[redacted]" in failure.message


def activity_error(cause: BaseException) -> ActivityError:
    error = ActivityError(
        "activity error",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="plan",
        activity_id="4",
        retry_state=RetryState.RETRY_STATE_NON_RETRYABLE_FAILURE,
    )
    error.__cause__ = cause
    return error


def test_workflow_side_failures_keep_kind_diagnostic_and_session():
    cause = AgentFailure(
        FailureKind.MODEL_ERROR, "forbidden", retryable=False, diagnostic="d", session="s"
    ).application_error()
    failure = failure_of(activity_error(cause), "plan", "planner", "local-planner")
    assert failure.kind is FailureKind.MODEL_ERROR
    assert (failure.message, failure.diagnostic, failure.session) == ("forbidden", "d", "s")
    assert (failure.step, failure.role, failure.model) == ("plan", "planner", "local-planner")


@pytest.mark.parametrize(
    ("cause", "kind"),
    [
        (
            TimeoutError("timed out", type=TimeoutType.START_TO_CLOSE, last_heartbeat_details=[]),
            FailureKind.TIMEOUT,
        ),
        (
            TimeoutError("lost", type=TimeoutType.HEARTBEAT, last_heartbeat_details=[]),
            FailureKind.INFRASTRUCTURE,
        ),
        (ApplicationError("boom", type="ValueError"), FailureKind.RUNTIME_CRASH),
        (ApplicationError("odd", type="epochvane.unknown"), FailureKind.RUNTIME_CRASH),
    ],
)
def test_other_activity_failures_are_classified(cause, kind):
    assert failure_of(activity_error(cause), "review", "reviewer", None).kind is kind


def test_the_session_id_survives_on_disk_and_only_a_well_formed_one_is_trusted(tmp_path):
    from epochvane.orchestration import activities

    class Pulse:
        def remember(self, session):
            self.session = session

    marker = tmp_path / "plan" / activities.SESSION_MARKER
    activities._remember_session(Pulse(), marker, "ses_d71dcec95ffeWWR6")
    assert activities._read_session(marker) == "ses_d71dcec95ffeWWR6"
    for planted in ("--dangerous-flag", "ses-1 --x", "", "a" * 200):
        marker.write_text(planted)
        assert activities._read_session(marker) is None
    assert activities._read_session(tmp_path / "missing") is None

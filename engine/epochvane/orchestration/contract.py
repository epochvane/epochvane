from enum import StrEnum
from typing import Literal

from epochvane.agents import PlannedTask, Review, TaskCheck, TaskResult, Validation
from epochvane.attachments import Attachment
from epochvane.resolution import ChangeSummary, RunSnapshot
from epochvane.resources.base import Model
from epochvane.resources.project import Repository
from epochvane.runtimes import FailureKind
from epochvane.scm import FileChange, Workspace

GateKind = Literal["approval", "failure", "budget"]


class Phase(StrEnum):
    PLANNING = "Planning"
    AWAITING_DECISION = "AwaitingDecision"
    IMPLEMENTING = "Implementing"
    REVIEWING = "Reviewing"
    PUBLISHING = "Publishing"
    COMPLETED = "Completed"
    REJECTED = "Rejected"
    FAILED = "Failed"
    STOPPED = "Stopped"


class Decision(Model):
    id: str
    approved: bool
    comment: str = ""
    model: str | None = None


class Guidance(Model):
    text: str
    interrupt: bool = False
    client_message_id: str | None = None
    attachments: tuple[Attachment, ...] = ()


class StopRequest(Model):
    reason: str = ""


class Failure(Model):
    kind: FailureKind
    step: str
    role: str | None = None
    model: str | None = None
    message: str
    diagnostic: str = ""
    session: str | None = None

    def describe(self) -> str:
        subject = f"{self.step} ({self.role}, {self.model})" if self.role else self.step
        lines = [f"{subject} failed: {self.kind}", self.message]
        if self.diagnostic:
            lines.append(f"```\n{self.diagnostic}\n```")
        return "\n\n".join(lines)


class PendingDecision(Model):
    id: str
    summary: str
    kind: GateKind = "approval"
    failure: Failure | None = None
    models: tuple[str, ...] = ()


class Publication(Model):
    branch: str
    commit: str | None
    pushed: bool
    url: str | None = None
    error: str | None = None


class RunStatus(Model):
    phase: Phase = Phase.PLANNING
    snapshot_digest: str
    plan_revision: int = 0
    completed_tasks: int = 0
    total_tasks: int = 0
    repair_round: int = 0
    workspace: Workspace | None = None
    pending_decision: PendingDecision | None = None
    review: Review | None = None
    publication: Publication | None = None
    results: tuple[TaskResult, ...] = ()
    failure: Failure | None = None
    models: dict[str, str] = {}
    change: ChangeSummary | None = None


class BranchCheck(Model):
    repository: Repository
    branch: str


class BranchVerdict(Model):
    refusal: str | None = None


class StepInput(Model):
    snapshot: RunSnapshot
    workspace: Workspace
    guidance: tuple[str, ...] = ()
    resume: str | None = None
    steered: bool = False
    attachments: tuple[Attachment, ...] = ()
    change: ChangeSummary | None = None


class TaskInput(StepInput):
    task: PlannedTask
    attempt: int = 0
    watch: bool = False


class CheckInput(StepInput):
    task: PlannedTask
    base: str
    attempt: int = 0
    test: Validation | None = None
    loop: str = ""


class ReplanInput(StepInput):
    finished: tuple[PlannedTask, ...] = ()
    remaining: tuple[PlannedTask, ...]
    check: TaskCheck
    first: int


class ReviewInput(StepInput):
    validation: Validation
    previous: Review | None = None
    resolved: tuple[str, ...] | None = None


class MergeInput(StepInput):
    files: tuple[str, ...]


class PublishInput(StepInput):
    pull_request: bool = False


class FinishInput(StepInput):
    summary: str = ""


class RouteInput(StepInput):
    message: str
    summary: str = ""
    plan: str = ""
    files: tuple[str, ...] = ()
    client_message_id: str | None = None


class Closing(Model):
    message: str
    files: tuple[FileChange, ...] = ()

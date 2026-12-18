from enum import StrEnum

from epochvane.agents import PlannedTask, Review, TaskResult, Validation
from epochvane.resolution import RunSnapshot
from epochvane.resources.base import Model
from epochvane.scm import Workspace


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


class Guidance(Model):
    text: str
    interrupt: bool = False
    client_message_id: str | None = None


class StopRequest(Model):
    reason: str = ""


class PendingDecision(Model):
    id: str
    summary: str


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


class StepInput(Model):
    snapshot: RunSnapshot
    workspace: Workspace
    guidance: tuple[str, ...] = ()


class TaskInput(StepInput):
    task: PlannedTask


class ReviewInput(StepInput):
    validation: Validation

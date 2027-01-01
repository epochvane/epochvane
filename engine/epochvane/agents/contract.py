from typing import Literal

from pydantic import Field

from epochvane.resources.base import Model


class PlannedTask(Model):
    id: str
    title: str
    instructions: str
    files: tuple[str, ...] = ()
    """The files the change goes in, so the implementer starts there instead of searching."""
    done_when: str = ""
    """What must be true when the task is finished."""
    test: str = ""
    """A command that checks this task on its own."""


class Plan(Model):
    summary: str
    tasks: tuple[PlannedTask, ...]
    blocked: str = ""
    """Why a run cannot do this request; empty for a normal plan."""
    title: str = ""
    """The pull request title for the whole change; empty for plans stored before it existed."""

    def describe(self) -> str:
        return "\n".join([self.summary, *(f"- {task.title}" for task in self.tasks)])


class TaskResult(Model):
    task_id: str
    summary: str
    loop: str = ""
    """Why the build was interrupted for making no progress; empty when it finished."""


TaskDecision = Literal["accept", "fix", "revise", "take_over", "ask"]


class TaskCheck(Model):
    decision: TaskDecision
    summary: str
    issues: tuple[str, ...] = ()


class Validation(Model):
    passed: bool
    report: str


class Review(Model):
    approved: bool
    summary: str
    issues: tuple[str, ...] = ()
    repeats: tuple[str, ...] = ()
    """Issues from the previous review that are still open and that the change since did not
    affect."""
    commit: str = ""
    """The checkpoint this review looked at; set by Epochvane, not by the reviewer."""


RouteKind = Literal["answer", "publish", "change", "update", "work"]


class Route(Model):
    kind: RouteKind
    reply: str = Field(min_length=1)
    pull_request: bool = False

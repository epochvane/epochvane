from datetime import datetime
from typing import Any, Literal

from epochvane.resources.base import Model

EventKind = Literal[
    "request",
    "chat.message",
    "chat.reply",
    "guidance",
    "interrupted",
    "phase",
    "plan",
    "decision.requested",
    "decision.answered",
    "agent.text",
    "agent.tool",
    "agent.thinking",
    "agent.retrying",
    "agent.failed",
    "decision.refused",
    "validation",
    "review",
    "publication",
    "closing",
    "checkpoint",
    "takeover",
    "task.check",
    "usage",
]


class RunEvent(Model):
    run: str
    at: datetime
    kind: EventKind
    message: str
    role: str | None = None
    step: str | None = None
    data: dict[str, Any] = {}
    seq: int = 0

from pydantic import BaseModel, ValidationError

from epochvane.resources.base import Model

from .contract import Plan, PlannedTask, Review, Route, TaskCheck


class ReplyFormatError(ValueError):
    pass


class _TaskReply(Model):
    title: str
    instructions: str
    files: tuple[str, ...] = ()
    done_when: str = ""
    test: str = ""


class _PlanReply(Model):
    title: str = ""
    summary: str = ""
    tasks: tuple[_TaskReply, ...] = ()
    blocked: str = ""


def parse_json[T: BaseModel](text: str, model: type[T]) -> T:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ReplyFormatError(f"no JSON object in reply: {text[:200]!r}")
    try:
        return model.model_validate_json(text[start : end + 1])
    except ValidationError as error:
        raise ReplyFormatError(str(error)) from error


def parse_plan(text: str, first: int = 1) -> Plan:
    reply = parse_json(text, _PlanReply)
    if reply.blocked.strip():
        return Plan(
            summary=reply.summary or reply.blocked.strip(),
            tasks=(),
            blocked=reply.blocked.strip(),
        )
    if "summary" not in reply.model_fields_set:
        raise ReplyFormatError("plan has no summary")
    if not reply.tasks:
        raise ReplyFormatError("plan has no tasks")
    tasks = tuple(
        PlannedTask(
            id=f"task-{index:02d}",
            title=task.title,
            instructions=task.instructions,
            files=task.files,
            done_when=task.done_when,
            test=task.test,
        )
        for index, task in enumerate(reply.tasks, start=first)
    )
    return Plan(summary=reply.summary, tasks=tasks, title=reply.title.strip())


def parse_check(text: str) -> TaskCheck:
    return parse_json(text, TaskCheck)


def parse_review(text: str) -> Review:
    return parse_json(text, Review)


def parse_route(text: str) -> Route:
    return parse_json(text, Route)

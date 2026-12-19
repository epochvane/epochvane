from epochvane.resolution import RunSnapshot

from .contract import PlannedTask, Validation

_PLAN_FORMAT = """Respond with only a JSON object:
{"summary": "<one paragraph>", "tasks": [{"title": "<short>", "instructions": "<detailed>"}]}
Keep tasks few, ordered and independently verifiable."""

_REVIEW_FORMAT = """Respond with only a JSON object:
{"approved": true|false, "summary": "<one paragraph>", "issues": ["<actionable issue>"]}
Approve only if the change fully meets the objective and all operator guidance, and validation
passed."""


_GUIDANCE = "Operator guidance (follow all of it; later notes override earlier ones):"


def _context(snapshot: RunSnapshot, guidance: tuple[str, ...]) -> str:
    context = snapshot.project.context
    lines = [f"Project: {snapshot.project_name}", f"Objective:\n{snapshot.run.objective.strip()}"]
    if guidance:
        notes = "\n".join(f"- {note.strip()}" for note in guidance)
        lines.append(f"{_GUIDANCE}\n{notes}")
    if context.instruction_files:
        lines.append(f"Read these files first if present: {', '.join(context.instruction_files)}")
    if context.exclude:
        lines.append(f"Never read or modify: {', '.join(context.exclude)}")
    return "\n\n".join(lines)


def planner_prompt(snapshot: RunSnapshot, guidance: tuple[str, ...] = ()) -> str:
    return "\n\n".join(
        [
            "You are the planner. Inspect the repository but do not modify it.",
            _context(snapshot, guidance),
            _PLAN_FORMAT,
        ]
    )


def implementer_prompt(
    snapshot: RunSnapshot, task: PlannedTask, guidance: tuple[str, ...] = ()
) -> str:
    validation = snapshot.project.validation.commands
    parts = [
        "You are the implementer. Make the change in the working directory. "
        "Do not commit, push or create branches.",
        _context(snapshot, guidance),
        f"Task: {task.title}\n\n{task.instructions}",
    ]
    if validation:
        parts.append(f"The change must pass: {'; '.join(validation)}")
    parts.append("Finish with a short summary of what you changed.")
    return "\n\n".join(parts)


def reviewer_prompt(
    snapshot: RunSnapshot, diff: str, validation: Validation, guidance: tuple[str, ...] = ()
) -> str:
    return "\n\n".join(
        [
            "You are the reviewer. Inspect the change but do not modify anything.",
            _context(snapshot, guidance),
            f"Diff against the base branch:\n```diff\n{diff or '(no changes)'}\n```",
            f"Validation {'passed' if validation.passed else 'FAILED'}:\n{validation.report}",
            _REVIEW_FORMAT,
        ]
    )


def repair_task(
    attempt: int, review_issues: tuple[str, ...], validation: Validation
) -> PlannedTask:
    issues = "\n".join(f"- {issue}" for issue in review_issues)
    failures = "" if validation.passed else f"\n\nValidation output:\n{validation.report}"
    return PlannedTask(
        id=f"repair-{attempt:02d}",
        title="Address review feedback",
        instructions=f"Resolve these issues:\n{issues or '- validation failed'}{failures}",
    )


def feedback_task(number: int, notes: tuple[str, ...]) -> PlannedTask:
    feedback = "\n".join(f"- {note.strip()}" for note in notes)
    return PlannedTask(
        id=f"feedback-{number:02d}",
        title="Apply operator feedback",
        instructions=f"Apply this feedback to the change:\n{feedback}",
    )


def continuation_prompt(guidance: tuple[str, ...] = (), rejected: str | None = None) -> str:
    opening = (
        f"Your previous reply could not be used: {rejected}"
        if rejected
        else "Your previous turn was interrupted or ended without a final answer. "
        "Continue from where you left off; do not start over."
    )
    parts = [opening]
    if guidance:
        notes = "\n".join(f"- {note.strip()}" for note in guidance)
        parts.append(f"{_GUIDANCE}\n{notes}")
    parts.append(
        "Give your final answer now, concisely, in exactly the format requested at the start "
        "of this session."
    )
    return "\n\n".join(parts)


def steered_prompt(guidance: tuple[str, ...]) -> str:
    notes = "\n".join(f"- {note.strip()}" for note in guidance)
    return (
        "The operator interrupted you with new guidance. Take it into account now, revising "
        "anything you have already done that conflicts with it, then carry on with the task. "
        "Do not start over.\n\n"
        f"{_GUIDANCE}\n{notes}\n\n"
        "When the task is done, give your final answer in exactly the format requested at the "
        "start of this session."
    )


def resumed_prompt(prompt: str, partial: str) -> str:
    return (
        f"{prompt}\n\nA previous attempt at this step was interrupted after producing:\n"
        f"```\n{partial.strip()}\n```\nBuild on it rather than starting over."
    )

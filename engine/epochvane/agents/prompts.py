from epochvane.resolution import RunSnapshot

from .contract import PlannedTask, Validation

_PLAN_FORMAT = """Respond with only a JSON object:
{"summary": "<one paragraph>", "tasks": [{"title": "<short>", "instructions": "<detailed>"}]}
Keep tasks few, ordered and independently verifiable."""

_REVIEW_FORMAT = """Respond with only a JSON object:
{"approved": true|false, "summary": "<one paragraph>", "issues": ["<actionable issue>"]}
Approve only if the change fully meets the objective and validation passed."""


def _context(snapshot: RunSnapshot) -> str:
    context = snapshot.project.context
    lines = [f"Project: {snapshot.project_name}", f"Objective:\n{snapshot.run.objective.strip()}"]
    if context.instruction_files:
        lines.append(f"Read these files first if present: {', '.join(context.instruction_files)}")
    if context.exclude:
        lines.append(f"Never read or modify: {', '.join(context.exclude)}")
    return "\n\n".join(lines)


def planner_prompt(snapshot: RunSnapshot) -> str:
    return "\n\n".join(
        [
            "You are the planner. Inspect the repository but do not modify it.",
            _context(snapshot),
            _PLAN_FORMAT,
        ]
    )


def implementer_prompt(snapshot: RunSnapshot, task: PlannedTask) -> str:
    validation = snapshot.project.validation.commands
    parts = [
        "You are the implementer. Make the change in the working directory. "
        "Do not commit, push or create branches.",
        _context(snapshot),
        f"Task: {task.title}\n\n{task.instructions}",
    ]
    if validation:
        parts.append(f"The change must pass: {'; '.join(validation)}")
    parts.append("Finish with a short summary of what you changed.")
    return "\n\n".join(parts)


def reviewer_prompt(snapshot: RunSnapshot, diff: str, validation: Validation) -> str:
    return "\n\n".join(
        [
            "You are the reviewer. Inspect the change but do not modify anything.",
            _context(snapshot),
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

from epochvane.agents import Plan
from epochvane.resolution import ChangeSummary

_MAX_TITLE = 72
_MAX_REQUEST = 4000


def short_title(*candidates: str) -> str:
    for candidate in candidates:
        for line in candidate.splitlines():
            text = " ".join(line.split()).rstrip(".")
            if text:
                if len(text) <= _MAX_TITLE:
                    return text
                cut = text[: _MAX_TITLE - 1]
                if " " in cut:
                    cut = cut.rsplit(" ", 1)[0]
                return cut.rstrip(". ") + "…"
    return "Update the project"


def requested_change(objective: str) -> ChangeSummary:
    title = short_title(objective)
    return ChangeSummary(title=title, latest=title, request=objective.strip())


def summarize_change(
    plan: Plan,
    objective: str,
    earlier: ChangeSummary | None = None,
    update: bool = False,
) -> ChangeSummary:
    latest = short_title(plan.title, objective)
    if earlier is None:
        return ChangeSummary(
            title=latest,
            latest=latest,
            summary=plan.summary.strip(),
            changes=tuple(task.title for task in plan.tasks),
            request=objective.strip(),
        )
    changes = earlier.changes
    if not update:
        changes = tuple(dict.fromkeys([*earlier.changes, *(task.title for task in plan.tasks)]))
    return earlier.model_copy(update={"latest": latest, "changes": changes})


def change_body(change: ChangeSummary) -> str:
    blocks: list[str] = []
    if change.summary:
        blocks.append("\n".join(_escape_summary_line(line) for line in change.summary.splitlines()))
    if change.changes:
        blocks.append(
            "\n".join(["## Changes", *("- " + " ".join(item.split()) for item in change.changes)])
        )
    if change.request:
        request = change.request
        if len(request) > _MAX_REQUEST:
            request = request[: _MAX_REQUEST - 1] + "…"
        blocks.append(
            "\n".join(["## Request", *(_quote_line(line) for line in request.splitlines())])
        )
    blocks.append("Opened by Epochvane.")
    return "\n\n".join(blocks)


def _escape_summary_line(line: str) -> str:
    stripped = line.lstrip()
    if stripped.startswith("/"):
        return line[: len(line) - len(stripped)] + "\\" + stripped
    return line


def _quote_line(line: str) -> str:
    return f"> {line}" if line.strip() else ">"

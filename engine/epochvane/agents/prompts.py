from epochvane.resolution import IMPLEMENTER, PLANNER, REVIEWER, TAKEOVER, RunSnapshot

from .contract import Plan, PlannedTask, Review, TaskCheck, Validation

_CAPABILITIES = """Epochvane itself commits, merges, pushes and opens pull requests, on the worker,
outside these steps. The builder only edits files and runs commands in the sandbox, where the
git directory is read-only, so it cannot commit, merge, rebase, push or open a pull request.
Bringing the branch up to date with the base branch, including its conflicts, is done by
Epochvane when the user asks for it in the chat after a run has finished."""

_BLOCKED = """Never plan a task that needs a git operation, and do not plan around something a run
cannot do. If the request needs it, respond with only
{"summary": "<one sentence>", "blocked": "<what is needed, why a run cannot do it, and what the
operator can do instead>"}. Committing, pushing or opening a pull request for the finished work
is not a reason to block, because Epochvane does that after the review."""

_NO_GIT_ISSUES = """Never ask the builder for a git operation (commit, merge, rebase, push, pull
request) and never list a missing git operation as an issue; judge only the content of the
files."""

_PLAN_FORMAT = """Respond with only a JSON object:
{"title": "<title of the whole change>", "summary": "<one paragraph>",
  "tasks": [{"title": "<short>", "instructions": "<detailed>",
  "files": ["<path the change goes in>"], "doneWhen": "<what must be true at the end>",
  "test": "<one command that checks this task>"}]}
The title and summary become the title and description of the pull request. Write the title in the
imperative, at most 70 characters, saying what changes, with no run id and no trailing period.
Write the summary for someone reviewing the change: what changes and why.
Each task is built by a separate, less capable coding model that sees only its own task, so
make tasks small and self-contained: one to three files, one behaviour, and a test it can run.
Prefer several small ordered tasks over one broad one. Put in the instructions what the builder
would otherwise have to search for: names, signatures, where things are and how they connect."""

_REVIEW_FORMAT = """Respond with only a JSON object:
{"approved": true|false, "summary": "<one paragraph>", "issues": ["<actionable issue>"],
 "repeats": ["<issue repeated from the previous review>"]}
Approve only if the change fully meets the objective and all operator guidance, and validation
passed. Leave repeats empty unless a previous review is shown."""

_CHECK_FORMAT = """Respond with only a JSON object:
{"decision": "accept|fix|revise|take_over|ask", "summary": "<one or two sentences>",
 "issues": ["<actionable issue>"]}
accept: the task is done and its test passes.
fix: the builder can correct it; list every issue.
revise: the plan itself is wrong, so the remaining tasks must be planned again; say why in issues.
take_over: the builder cannot do this task and a stronger model should finish it.
ask: only the operator can decide; put the question in summary.
Later tasks are not built yet, so their absence is not an issue."""


_ROUTE_FORMAT = """Respond with only a JSON object:
{"kind": "answer|publish|change|update|work", "reply": "<text shown to the user>",
 "pullRequest": true|false}
answer: a question about the work; reply is the full answer.
publish: the user only wants to commit, push or open a pull or merge request; set pullRequest to
true only if they want a pull or merge request; reply is one short sentence such as
'Pushing the branch and opening a PR.'
change: one small, clear change that needs no plan; reply is one short sentence saying what you
will do.
update: the user wants the branch brought up to date with the base branch: update, sync, merge or
rebase it, or resolve its conflicts, even if they also ask to push; Epochvane merges the base
into the branch and never rebases; reply is one short sentence such as 'Merging main into the
branch.'
work: anything larger or unclear; reply is one short sentence.
If the user wants other changes as well as an update, choose update and say in the reply that
they can ask for the other changes afterwards.
If the user wants changes as well as publishing, choose change or work and say in the reply that
they can ask to push afterwards; this does not apply to update."""

_GUIDANCE = "Operator guidance (follow all of it; later notes override earlier ones):"


def _context(snapshot: RunSnapshot, guidance: tuple[str, ...]) -> str:
    context = snapshot.project.context
    lines = [f"Project: {snapshot.project_name}", f"Objective:\n{snapshot.run.objective.strip()}"]
    if continuation := snapshot.continuation:
        lines.append(
            "This run continues an earlier one. The working directory already holds that run's "
            f"changes (branch {continuation.branch}); build on them rather than starting over, "
            "and keep the result a coherent whole."
        )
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
            _CAPABILITIES,
            _BLOCKED,
            _PLAN_FORMAT,
        ]
    )


def replanner_prompt(
    snapshot: RunSnapshot,
    finished: tuple[PlannedTask, ...],
    remaining: tuple[PlannedTask, ...],
    check: TaskCheck,
    guidance: tuple[str, ...] = (),
) -> str:
    finished_lines = "\n".join(f"- {task.title}" for task in finished) or "- none"
    remaining_lines = (
        "\n".join(f"- {task.title}: {task.instructions[:300]}" for task in remaining) or "- none"
    )
    why = f"Why the plan is wrong:\n{check.summary}"
    if check.issues:
        why += "\n" + "\n".join(f"- {issue}" for issue in check.issues)
    return "\n\n".join(
        [
            "You are the planner. The plan for this run turned out to be wrong and its remaining "
            "tasks must be planned again. Inspect the repository but do not modify it.",
            _context(snapshot, guidance),
            "Finished tasks, already in the working directory (keep them; do not plan them "
            f"again):\n{finished_lines}",
            "Tasks to replace (the first may be partly built in the working directory):\n"
            f"{remaining_lines}",
            why,
            "Return only the tasks still to do; the summary describes the whole change.",
            _CAPABILITIES,
            _BLOCKED,
            _PLAN_FORMAT,
        ]
    )


def route_prompt(
    snapshot: RunSnapshot, message: str, summary: str, plan: str, files: tuple[str, ...]
) -> str:
    base = snapshot.project.repository.default_branch
    branch = snapshot.continuation.branch if snapshot.continuation else snapshot.branch
    parts = [
        "You are the architect in a chat about finished work. "
        "The working directory holds the work. Read files only if you need them to answer; "
        "do not modify anything.",
        f"Project: {snapshot.project_name}",
        f"Branch: {branch}, base branch: {base}",
    ]
    if summary:
        parts.append(f"What the run did:\n{summary[:4000]}")
    if plan:
        parts.append(f"Its plan:\n{plan[:4000]}")
    if files:
        listing = "\n".join(f"- {path}" for path in files[:50])
        if len(files) > 50:
            listing += f"\n... and {len(files) - 50} more"
        parts.append(f"Changed files:\n{listing}")
    if snapshot.project.context.exclude:
        parts.append(f"Never read or modify: {', '.join(snapshot.project.context.exclude)}")
    parts.append(f"The user now says:\n{message.strip()}")
    parts.append(_ROUTE_FORMAT)
    return "\n\n".join(parts)


def direct_plan(objective: str) -> Plan:
    title = next(iter(objective.strip().splitlines()), "")[:80] or "Make the change"
    task = PlannedTask(
        id="task-01",
        title=title,
        instructions="Make the change the objective asks for, and nothing beyond it.",
    )
    return Plan(summary=title, tasks=(task,), title=title)


def implementer_prompt(
    snapshot: RunSnapshot, task: PlannedTask, guidance: tuple[str, ...] = ()
) -> str:
    validation = snapshot.project.validation.commands
    parts = [
        "You are the implementer. Make the change in the working directory. "
        "Do not commit, push or create branches.",
        _context(snapshot, guidance),
        task_brief(task),
        "Read what the task needs, then start editing; the files in scope are where the change "
        "goes. Run the task's test before you finish.",
    ]
    if validation:
        parts.append(f"The change must pass: {'; '.join(validation)}")
    parts.append("Finish with a short summary of what you changed.")
    return "\n\n".join(parts)


def task_brief(task: PlannedTask) -> str:
    lines = [f"Task: {task.title}", "", task.instructions]
    if task.files:
        lines += ["", f"Files in scope: {', '.join(task.files)}"]
    if task.done_when:
        lines += ["", f"Done when: {task.done_when}"]
    if task.test:
        lines += ["", f"Check it with: {task.test}"]
    return "\n".join(lines)


def takeover_task(issues: tuple[str, ...], validation: Validation) -> PlannedTask:
    """The architect finishing what the builder could not, from the last review and validation."""
    listed = "\n".join(f"- {issue}" for issue in issues) or "- validation failed"
    failures = "" if validation.passed else f"\n\nValidation output:\n{validation.report}"
    return PlannedTask(
        id="takeover",
        title="Finish what the repair rounds could not",
        instructions=(
            "The builder ran out of repair rounds. Read the change so far and fix what is left so "
            "the objective is met and validation passes. Keep the work already done where it "
            f"is right.\n\nOutstanding issues:\n{listed}{failures}"
        ),
    )


DIFF_BUDGET = 48_000
"""Bytes of diff a review prompt carries. A large change is reviewed by reading the files: the
whole diff could exceed the model's context and the size of one command-line argument."""


def reviewer_prompt(
    snapshot: RunSnapshot,
    diff: str,
    validation: Validation,
    guidance: tuple[str, ...] = (),
    budget: int = DIFF_BUDGET,
    previous: Review | None = None,
    since: str = "",
    resolved: tuple[str, ...] | None = None,
) -> str:
    shown, omitted = fit_diff(diff, budget)
    parts = [
        "You are the reviewer. Inspect the change but do not modify anything.",
        _context(snapshot, guidance),
        f"Diff against the base branch:\n```diff\n{shown or '(no changes)'}\n```",
    ]
    if omitted:
        listing = "\n".join(f"- {path} (+{added} -{removed})" for path, added, removed in omitted)
        parts.append(
            "The change is too large to show in full. These files also changed; read them in "
            f"the working directory and review them as carefully as the diff above:\n{listing}"
        )
    if previous is not None and previous.issues:
        since_shown, since_omitted = fit_diff(since, CHECK_DIFF_BUDGET)
        previous_lines = "\n".join(f"- {issue}" for issue in previous.issues)
        parts.append(
            f"Issues from the previous review:\n{previous_lines}\n\n"
            f"Diff since the previous review:\n```diff\n{since_shown or '(no changes)'}\n```\n\n"
            "List an issue in repeats, as well as in issues, when it is still open and the diff "
            "since that review did not change what the issue is about; an issue the diff did "
            "work on, even if not finished, is not a repeat."
        )
        if since_omitted:
            listing = "\n".join(
                f"- {path} (+{added} -{removed})" for path, added, removed in since_omitted
            )
            parts.append(
                "The change since the previous review is too large to show in full. These files "
                f"also changed; read them in the working directory and review them as carefully "
                f"as the diff above:\n{listing}"
            )
    if resolved is not None:
        base = snapshot.project.repository.default_branch
        section = (
            f"Epochvane has already merged the base branch {base} into this branch and records "
            "that merge itself, with both parents, so do not check for it or ask for it."
        )
        if resolved:
            listing = "\n".join(f"- {path}" for path in resolved)
            section += (
                "\n\nCheck only the resolved content of these files:\n"
                f"{listing}\n"
                "that both sides' intent is kept and no conflict markers remain."
            )
        else:
            section += "\n\nThe merge had no conflicts, so check only what was changed after it."
        parts.append(section)
    parts += [
        f"Validation {'passed' if validation.passed else 'FAILED'}:\n{validation.report}",
        _CAPABILITIES,
        _NO_GIT_ISSUES,
        _REVIEW_FORMAT,
    ]
    return "\n\n".join(parts)


CHECK_DIFF_BUDGET = 24_000


def checker_prompt(
    snapshot: RunSnapshot,
    task: PlannedTask,
    diff: str,
    test: Validation | None,
    loop: str = "",
    guidance: tuple[str, ...] = (),
    can_take_over: bool = False,
) -> str:
    shown, omitted = fit_diff(diff, CHECK_DIFF_BUDGET)
    parts: list[str] = [
        "You are the architect checking one finished task. Inspect the change but do not "
        "modify anything.",
        f"Project: {snapshot.project_name}",
    ]
    if guidance:
        notes = "\n".join(f"- {note.strip()}" for note in guidance)
        parts.append(f"{_GUIDANCE}\n{notes}")
    if snapshot.project.context.exclude:
        parts.append(f"Never read or modify: {', '.join(snapshot.project.context.exclude)}")
    parts.append(task_brief(task))
    parts.append(f"Diff made by this task:\n```diff\n{shown or '(no changes)'}\n```")
    if omitted:
        listing = "\n".join(f"- {path} (+{added} -{removed})" for path, added, removed in omitted)
        parts.append(
            "The change is too large to show in full. These files also changed; read them in "
            f"the working directory and check them as carefully as the diff above:\n{listing}"
        )
    if test is None:
        parts.append("The task has no test; judge the diff alone.")
    else:
        parts.append(f"Task test {'passed' if test.passed else 'FAILED'}:\n{test.report}")
    if loop:
        parts.append(f"The builder was interrupted because it was looping:\n{loop}")
    parts.append(_CAPABILITIES)
    parts.append(_NO_GIT_ISSUES)
    parts.append(_CHECK_FORMAT)
    if not can_take_over:
        parts.append("This profile has no takeover role; do not choose take_over.")
    return "\n\n".join(parts)


def fit_diff(diff: str, budget: int) -> tuple[str, list[tuple[str, int, int]]]:
    """The per-file sections of a git diff that fit in `budget` bytes, whole and in order; the
    rest as (path, added, removed)."""
    sections: list[str] = []
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git ") or not sections:
            sections.append(line)
        else:
            sections[-1] += line
    shown: list[str] = []
    omitted: list[tuple[str, int, int]] = []
    used = 0
    for section in sections:
        size = len(section.encode())
        if used + size <= budget:
            shown.append(section)
            used += size
        else:
            omitted.append(_section_stats(section))
    return "".join(shown).rstrip("\n"), omitted


def _section_stats(section: str) -> tuple[str, int, int]:
    lines = section.splitlines()
    header = lines[0] if lines else ""
    path = header.rsplit(" b/", 1)[-1] if " b/" in header else header
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    return path, added, removed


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


def resolve_conflicts_task(
    base_branch: str, files: tuple[str, ...], left: tuple[str, ...] = ()
) -> PlannedTask:
    listed = "\n".join(f"- {path}" for path in files)
    instructions = (
        f"Epochvane is merging the base branch {base_branch} into this branch and has left "
        f"the merge in progress. These files conflict:\n{listed}\n\n"
        "Remove the conflict markers (<<<<<<<, =======, >>>>>>>) in those files, keeping the "
        "intent of both sides. The part above ======= is this branch and the part below is the "
        f"base branch ({base_branch}).\n\n"
        "A listed file without markers was deleted or renamed on one side, or is binary: decide "
        "which version is right and keep or delete the file.\n\n"
        "Change other files only where the resolution needs it.\n\n"
        "Run no git command that changes the repository: Epochvane commits the merge with both "
        "parents afterwards."
    )
    if left:
        left_listed = "\n".join(f"- {path}" for path in left)
        instructions += (
            f"\n\nAn earlier attempt left conflict markers in these files:\n{left_listed}"
        )
    return PlannedTask(
        id="update-01",
        title=f"Resolve the conflicts with {base_branch}",
        instructions=instructions,
        files=files,
        done_when="No conflict markers are left in these files and both sides' intent is kept.",
    )


def fix_task(task: PlannedTask, check: TaskCheck, test: Validation | None) -> PlannedTask:
    issues = check.issues or (check.summary,)
    listed = "\n".join(f"- {issue}" for issue in issues)
    instructions = (
        f"{task.instructions}\n\nAn earlier attempt at this task is already in the working "
        "directory. It was checked and is not finished. Keep what is right and resolve these "
        f"issues:\n{listed}"
    )
    if test is not None and not test.passed:
        instructions += f"\n\nTest output:\n{test.report}"
    return task.model_copy(update={"instructions": instructions})


def feedback_task(number: int, notes: tuple[str, ...], prefix: str = "feedback") -> PlannedTask:
    feedback = "\n".join(f"- {note.strip()}" for note in notes)
    return PlannedTask(
        id=f"{prefix}-{number:02d}",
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


def attachments_note(
    role: str,
    directory: str,
    files: tuple[str, ...],
    requested: frozenset[str] = frozenset(),
    sees: bool = False,
) -> str:
    if not files:
        return ""
    lines = ["The operator attached images. They are outside the repository and read-only:"]
    for file in files:
        suffix = " (sent with the current request)" if file in requested else ""
        lines.append(f"- {directory}/{file}{suffix}")
    parts = ["\n".join(lines)]
    if role in (PLANNER, REVIEWER):
        parts.append(
            "Look at each image that matters here before you answer, with your file reading tool "
            "(for example Claude Code's Read tool, which shows images). If you cannot see an "
            "image, say so plainly instead of guessing what it shows."
        )
    if role == PLANNER:
        parts.append(
            "If you are writing a plan, the builder may not be able to see images. Write into "
            "each task's instructions everything that task needs from them: layout, sizes, "
            "colours and the exact text. Never tell a task only to look at an image."
        )
    if role in (IMPLEMENTER, TAKEOVER):
        parts.append(
            "Look at the images your task needs with your file reading tool."
            if sees
            else "If your model cannot see images, follow the written instructions and guidance "
            "and do not guess what an image shows."
        )
    parts.append("Never copy these images into the repository.")
    return "\n\n".join(parts)


def resumed_prompt(prompt: str, partial: str) -> str:
    return (
        f"{prompt}\n\nA previous attempt at this step was interrupted after producing:\n"
        f"```\n{partial.strip()}\n```\nBuild on it rather than starting over."
    )

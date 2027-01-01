from epochvane.agents import Plan, PlannedTask
from epochvane.orchestration.describing import (
    change_body,
    requested_change,
    short_title,
    summarize_change,
)
from epochvane.resolution import ChangeSummary


def plan(title, summary="Summary.", tasks=("First task", "Second task")):
    return Plan(
        title=title,
        summary=summary,
        tasks=tuple(PlannedTask(id="task-01", title=name, instructions="Do it.") for name in tasks),
    )


def test_short_title_uses_first_non_blank_line():
    assert short_title("  \n\n  Add   login   flow..  \nIgnored") == "Add login flow"
    assert short_title("", "  \nFallback title.") == "Fallback title"


def test_short_title_falls_back():
    assert short_title() == "Update the project"
    assert short_title("", "  \n\t") == "Update the project"


def test_short_title_shortens_at_word_boundary():
    title = "word " * 20
    result = short_title(title)
    assert result.endswith("…")
    assert len(result) <= 72
    assert "word word" in result
    assert set(result[:-1].split()) == {"word"}


def test_requested_change_fallback():
    change = requested_change("  Add login flow.\nDetails follow.  ")
    assert change == ChangeSummary(
        title="Add login flow", latest="Add login flow", request="Add login flow.\nDetails follow."
    )


def test_first_run_uses_plan():
    change = summarize_change(plan("Add login", "  Adds login.  "), " Add login please. ")
    assert change.title == "Add login"
    assert change.latest == "Add login"
    assert change.summary == "Adds login."
    assert change.changes == ("First task", "Second task")
    assert change.request == "Add login please."


def test_first_run_falls_back_to_objective_title():
    change = summarize_change(plan("", "Summary.", tasks=()), "Fix the crash.")
    assert change.title == "Fix the crash"
    assert change.latest == "Fix the crash"
    assert change.changes == ()


def test_follow_up_keeps_first_title_summary_and_request():
    first = summarize_change(plan("Add login", "First summary."), "Add login.")
    follow = summarize_change(
        plan("Add logout", "Second summary.", tasks=("Second task", "Third task")),
        "Add logout.",
        earlier=first,
    )
    assert follow.title == "Add login"
    assert follow.latest == "Add logout"
    assert follow.summary == "First summary."
    assert follow.request == "Add login."
    assert follow.changes == ("First task", "Second task", "Third task")


def test_update_run_adds_no_changes():
    first = summarize_change(plan("Add login", "First summary."), "Add login.")
    update = summarize_change(
        plan("Merge base", "Merged.", tasks=("New task",)),
        "Merge base.",
        earlier=first,
        update=True,
    )
    assert update.latest == "Merge base"
    assert update.changes == first.changes
    assert update.title == first.title


def test_change_body_full():
    change = ChangeSummary(
        title="Add login",
        latest="Add login",
        summary="Adds login.\n\nMore detail.",
        changes=("First  task", "Second\ttask"),
        request="Add login.\n\nPlease review.",
    )
    assert change_body(change) == (
        "Adds login.\n\nMore detail.\n\n"
        "## Changes\n- First task\n- Second task\n\n"
        "## Request\n> Add login.\n>\n> Please review.\n\n"
        "Opened by Epochvane."
    )


def test_change_body_omits_empty_sections():
    change = ChangeSummary(title="Update", latest="Update")
    assert change_body(change) == "Opened by Epochvane."


def test_change_body_quotes_request_quick_action():
    change = ChangeSummary(title="Update", latest="Update", request="/close")
    assert change_body(change) == "## Request\n> /close\n\nOpened by Epochvane."


def test_change_body_escapes_summary_quick_action():
    change = ChangeSummary(title="Update", latest="Update", summary="/close\nDone.")
    assert change_body(change) == "\\/close\nDone.\n\nOpened by Epochvane."


def test_change_body_truncates_long_request():
    change = ChangeSummary(title="Update", latest="Update", request="x" * 5000)
    body = change_body(change)
    request_lines = body.splitlines()[1:-2]
    assert len(request_lines) == 1
    assert len(request_lines[0]) == 2 + 4000
    assert request_lines[0].endswith("…")

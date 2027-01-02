import pytest

from epochvane.agents import (
    ReplyFormatError,
    TaskResult,
    Validation,
    parse_check,
    parse_plan,
    parse_review,
    parse_route,
    repair_task,
    route_prompt,
)


def test_parses_plan_wrapped_in_prose():
    plan = parse_plan(
        'Here you go:\n```json\n{"summary": "s", "tasks": ['
        '{"title": "A", "instructions": "do a"}, {"title": "B", "instructions": "do b"}]}\n```'
    )
    assert [t.id for t in plan.tasks] == ["task-01", "task-02"]
    assert plan.describe() == "s\n- A\n- B"


@pytest.mark.parametrize("text", ["no json", '{"summary": "s", "tasks": []}', '{"summary": "s"}'])
def test_rejects_bad_plans(text):
    with pytest.raises(ReplyFormatError):
        parse_plan(text)


def test_blocked_plan_reply_has_no_tasks():
    plan = parse_plan('{"blocked": "needs a merge"}')
    assert plan.blocked == "needs a merge"
    assert plan.tasks == ()
    assert plan.summary == "needs a merge"


def test_blocked_plan_reply_ignores_tasks():
    plan = parse_plan(
        '{"summary": "s", "blocked": "needs a merge", '
        '"tasks": [{"title": "A", "instructions": "a"}]}'
    )
    assert plan.blocked == "needs a merge"
    assert plan.tasks == ()


def test_normal_plan_has_no_blocked_reason():
    plan = parse_plan('{"summary": "s", "tasks": [{"title": "A", "instructions": "a"}]}')
    assert plan.blocked == ""


def test_plan_without_summary_is_rejected():
    with pytest.raises(ReplyFormatError):
        parse_plan('{"tasks": [{"title": "A", "instructions": "a"}]}')


def test_parse_plan_keeps_and_strips_a_title():
    plan = parse_plan(
        '{"title": "  Fix the typo  ", "summary": "s", '
        '"tasks": [{"title": "A", "instructions": "a"}]}'
    )
    assert plan.title == "Fix the typo"


def test_parse_plan_accepts_a_reply_without_a_title():
    plan = parse_plan('{"summary": "s", "tasks": [{"title": "A", "instructions": "a"}]}')
    assert plan.title == ""


def test_planner_prompt_asks_for_a_title(config_dir):
    from epochvane.agents import planner_prompt

    assert '"title": "<title of the whole change>"' in planner_prompt(_snapshot(config_dir))


def test_direct_plan_takes_its_title_from_the_objective():
    from epochvane.agents import direct_plan

    assert direct_plan("Fix the typo\nmore").title == "Fix the typo"


def test_parses_check_wrapped_in_prose():
    check = parse_check(
        'Here is the check:\n```json\n{"decision": "fix", "summary": "s", "issues": ["fix x"]}\n```'
    )
    assert check.decision == "fix"
    assert check.summary == "s"
    assert check.issues == ("fix x",)


def test_parse_check_rejects_unknown_decision():
    with pytest.raises(ReplyFormatError):
        parse_check('{"decision": "shrug", "summary": "s"}')


def test_parse_plan_can_start_numbering_after_earlier_tasks():
    plan = parse_plan(
        '{"summary": "s", "tasks": [{"title": "A", "instructions": "do a"}, '
        '{"title": "B", "instructions": "do b"}]}',
        4,
    )
    assert [t.id for t in plan.tasks] == ["task-04", "task-05"]


def test_task_result_loop_defaults_to_empty():
    assert TaskResult(task_id="task-01", summary="s").loop == ""


def test_parses_review():
    review = parse_review('{"approved": false, "summary": "s", "issues": ["fix x"]}')
    assert not review.approved
    assert review.issues == ("fix x",)


def test_parse_review_reads_repeats_and_defaults_to_empty():
    review = parse_review(
        '{"approved": false, "summary": "s", "issues": ["fix x"], "repeats": ["fix x"]}'
    )
    assert review.repeats == ("fix x",)
    assert parse_review('{"approved": false, "summary": "s", "issues": ["fix x"]}').repeats == ()
    from epochvane.agents import Review

    assert Review(approved=False, summary="s", issues=("fix x",)).commit == ""
    assert Review(approved=False, summary="s", issues=("fix x",)).repeats == ()


def test_repair_task_includes_issues_and_failed_validation():
    task = repair_task(1, ("fix x",), Validation(passed=False, report="boom"))
    assert task.id == "repair-01"
    assert "- fix x" in task.instructions
    assert "boom" in task.instructions


def test_prompts_carry_operator_guidance(config_dir):
    from epochvane.agents import feedback_task, implementer_prompt, planner_prompt, reviewer_prompt
    from epochvane.config import YamlConfigurationProvider
    from epochvane.resolution import RunResolver
    from epochvane.resources import AgentRun

    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    notes = ("Use tabs", "Actually, use spaces")
    task = feedback_task(1, notes[1:])
    prompts = [
        planner_prompt(snapshot, notes),
        implementer_prompt(snapshot, task, notes),
        reviewer_prompt(snapshot, "", Validation(passed=True, report="ok"), notes),
    ]
    for prompt in prompts:
        assert "- Use tabs\n- Actually, use spaces" in prompt
    assert "Operator guidance" not in planner_prompt(snapshot)
    assert (task.id, "- Actually, use spaces") == (
        "feedback-01",
        task.instructions.splitlines()[-1],
    )


def test_prompts_include_continuation_context_when_set(config_dir):
    from epochvane.agents import feedback_task, implementer_prompt, planner_prompt, reviewer_prompt
    from epochvane.config import YamlConfigurationProvider
    from epochvane.resolution import Continuation, RunResolver
    from epochvane.resources import AgentRun

    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    task = feedback_task(1, ("do it",))

    for prompt in (
        planner_prompt(snapshot),
        implementer_prompt(snapshot, task, ()),
        reviewer_prompt(snapshot, "", Validation(passed=True, report="ok")),
    ):
        assert "continues an earlier one" not in prompt

    continued = snapshot.model_copy(
        update={
            "continuation": Continuation(
                parent_uid="u-0", branch="epochvane/demo-abc12345", base=""
            )
        }
    )
    for prompt in (
        planner_prompt(continued),
        implementer_prompt(continued, task, ()),
        reviewer_prompt(continued, "", Validation(passed=True, report="ok")),
    ):
        assert "This run continues an earlier one" in prompt
        assert "epochvane/demo-abc12345" in prompt


def _section(path: str, lines: int) -> str:
    body = "".join(f"+line {i}\n" for i in range(lines))
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -0,0 +1,{lines} @@\n{body}"
    )


def test_a_large_diff_is_cut_to_whole_files_and_the_rest_listed():
    from epochvane.agents.prompts import fit_diff

    diff = _section("small.go", 3) + _section("huge.go", 5000) + _section("after.go", 2)
    shown, omitted = fit_diff(diff, budget=2000)
    assert "diff --git a/small.go" in shown
    assert "diff --git a/after.go" in shown
    assert "huge.go" not in shown
    assert omitted == [("huge.go", 5000, 0)]
    assert fit_diff(diff, budget=10**9) == (diff.rstrip("\n"), [])
    assert fit_diff("", budget=10) == ("", [])


def test_the_review_prompt_stays_small_and_names_files_left_out(config_dir):
    from epochvane.agents import reviewer_prompt
    from epochvane.config import YamlConfigurationProvider
    from epochvane.resolution import RunResolver
    from epochvane.resources import AgentRun

    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    diff = "".join(_section(f"f{i}.js", 400) for i in range(40))
    assert len(diff) > 150_000
    prompt = reviewer_prompt(snapshot, diff, Validation(passed=True, report="ok"))
    assert len(prompt.encode()) < 60_000
    assert "read them in the working directory" in prompt
    assert "- f39.js (+400 -0)" in prompt
    assert reviewer_prompt(snapshot, _section("a.go", 2), Validation(passed=True, report="ok"))
    small = reviewer_prompt(snapshot, _section("a.go", 2), Validation(passed=True, report="ok"))
    assert "too large" not in small


def test_a_plan_carries_each_tasks_files_done_condition_and_test():
    text = (
        '{"summary": "s", "tasks": [{"title": "Add Div", "instructions": "in calc.go", '
        '"files": ["calc.go", "calc_test.go"], "doneWhen": "Div(1, 0) errors", '
        '"test": "go test ./..."}, {"title": "Docs", "instructions": "readme"}]}'
    )
    first, second = parse_plan(text).tasks
    assert first.files == ("calc.go", "calc_test.go")
    assert first.done_when == "Div(1, 0) errors"
    assert first.test == "go test ./..."
    assert (second.files, second.done_when, second.test) == ((), "", "")


def test_the_builder_gets_the_task_brief_and_the_planner_is_told_to_keep_tasks_small():
    from epochvane.agents import PlannedTask, task_brief

    task = PlannedTask(
        id="task-01",
        title="Add Div",
        instructions="Add it next to Add.",
        files=("calc.go",),
        done_when="Div(1, 0) returns an error",
        test="go test ./...",
    )
    brief = task_brief(task)
    assert "Files in scope: calc.go" in brief
    assert "Done when: Div(1, 0) returns an error" in brief
    assert "Check it with: go test ./..." in brief
    plain = task_brief(PlannedTask(id="task-02", title="T", instructions="I"))
    assert plain == "Task: T\n\nI"

    from epochvane.agents.prompts import _PLAN_FORMAT

    assert "one to three files" in _PLAN_FORMAT
    assert '"doneWhen"' in _PLAN_FORMAT


def test_route_prompt_carries_context_and_stays_bounded(config_dir):
    from epochvane.config import YamlConfigurationProvider
    from epochvane.resolution import RunResolver
    from epochvane.resources import AgentRun

    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    prompt = route_prompt(
        snapshot, "what did you change in git.py?", "Changed git.py", "Fix git.py", ("git.py",)
    )
    assert prompt.startswith("You are the architect in a chat about finished work.")
    assert "base branch: main" in prompt
    assert "update:" in prompt
    assert "what did you change in git.py?" in prompt
    assert "Changed git.py" in prompt
    assert "git.py" in prompt
    assert "secrets/**" in prompt
    bounded = route_prompt(
        snapshot,
        "create a PR",
        "x" * 50_000,
        "y" * 50_000,
        tuple(f"f{i}.py" for i in range(60)),
    )
    assert len(bounded) < 12_000
    assert "f49.py" in bounded and "f50.py" not in bounded
    assert "10 more" in bounded
    assert "What the run did:" not in route_prompt(snapshot, "hi", "", "", ())


def test_parse_route_accepts_prose_and_reads_pull_request():
    route = parse_route(
        'Sure:\n{"kind": "publish", "reply": "Pushing the branch and opening a PR.", '
        '"pullRequest": true}'
    )
    assert (route.kind, route.pull_request) == ("publish", True)
    assert parse_route('{"kind": "answer", "reply": "It changed git.py."}').pull_request is False
    assert parse_route('{"kind": "update", "reply": "Merging main."}').kind == "update"


@pytest.mark.parametrize(
    "text",
    ['{"kind": "publish-now", "reply": "x"}', '{"kind": "answer", "reply": ""}'],
)
def test_parse_route_rejects_unknown_kind_and_empty_reply(text):
    with pytest.raises(ReplyFormatError):
        parse_route(text)


def test_a_takeover_task_lists_what_is_left():
    from epochvane.agents import takeover_task

    task = takeover_task(("tests fail",), Validation(passed=False, report="exit 1"))
    assert task.id == "takeover"
    assert "- tests fail" in task.instructions
    assert "exit 1" in task.instructions


def _snapshot(config_dir):
    from epochvane.config import YamlConfigurationProvider
    from epochvane.resolution import RunResolver
    from epochvane.resources import AgentRun

    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    return RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)


def test_reviewer_prompt_shows_previous_issues_and_diff_since(config_dir):
    from epochvane.agents import Review, Validation, reviewer_prompt

    snapshot = _snapshot(config_dir)
    prompt = reviewer_prompt(
        snapshot,
        "",
        Validation(passed=True, report="ok"),
        previous=Review(approved=False, summary="s", issues=("fix x",)),
    )
    assert "Issues from the previous review" in prompt
    assert "- fix x" in prompt
    assert "(no changes)" in prompt
    assert "repeats" in prompt
    assert "still open" in prompt
    assert "not a repeat" in prompt
    with_since = reviewer_prompt(
        snapshot,
        "",
        Validation(passed=True, report="ok"),
        previous=Review(approved=False, summary="s", issues=("fix x",)),
        since=_section("a.go", 2),
    )
    assert "Diff since the previous review" in with_since
    assert "diff --git a/a.go" in with_since
    assert "Issues from the previous review" not in reviewer_prompt(
        snapshot, "", Validation(passed=True, report="ok")
    )
    assert "Issues from the previous review" not in reviewer_prompt(
        snapshot,
        "",
        Validation(passed=True, report="ok"),
        previous=Review(approved=False, summary="s"),
    )


def test_reviewer_prompt_lists_files_left_out_of_diff_since(config_dir):
    from epochvane.agents import Review, Validation, reviewer_prompt

    snapshot = _snapshot(config_dir)
    since = "".join(_section(f"f{i}.js", 400) for i in range(40))
    prompt = reviewer_prompt(
        snapshot,
        "",
        Validation(passed=True, report="ok"),
        previous=Review(approved=False, summary="s", issues=("fix x",)),
        since=since,
    )
    assert "read them in the working directory" in prompt
    assert "- f39.js (+400 -0)" in prompt


def test_checker_prompt_carries_brief_diff_test_and_loop_but_not_objective(config_dir):
    from epochvane.agents import PlannedTask, checker_prompt

    snapshot = _snapshot(config_dir)
    task = PlannedTask(
        id="task-01",
        title="Add Div",
        instructions="Add it next to Add.",
        files=("calc.go",),
        done_when="Div(1, 0) returns an error",
        test="go test ./...",
    )
    prompt = checker_prompt(
        snapshot,
        task,
        _section("calc.go", 2),
        Validation(passed=False, report="boom-test"),
        loop="ran go test ./... 3 times with the same failures",
    )
    assert prompt.startswith(
        "You are the architect checking one finished task. "
        "Inspect the change but do not modify anything."
    )
    assert "Task: Add Div" in prompt
    assert "diff --git a/calc.go" in prompt
    assert "Task test FAILED:\nboom-test" in prompt
    assert "The builder was interrupted because it was looping:" in prompt
    assert "ran go test ./... 3 times" in prompt
    assert "Write a report" not in prompt
    assert "This profile has no takeover role; do not choose take_over." in prompt


def test_checker_prompt_stays_small_and_names_files_left_out(config_dir):
    from epochvane.agents import PlannedTask, checker_prompt

    snapshot = _snapshot(config_dir)
    task = PlannedTask(id="task-01", title="T", instructions="I")
    diff = "".join(_section(f"f{i}.js", 400) for i in range(60))
    assert len(diff) > 200_000
    prompt = checker_prompt(snapshot, task, diff, Validation(passed=True, report="ok"))
    assert len(prompt.encode()) < 40_000
    assert "read them in the working directory" in prompt
    assert "- f49.js (+400 -0)" in prompt
    assert "The task has no test" not in prompt
    assert "(no changes)" in checker_prompt(snapshot, task, "", None)


def test_checker_prompt_without_a_test_judges_the_diff_alone(config_dir):
    from epochvane.agents import PlannedTask, checker_prompt

    prompt = checker_prompt(
        _snapshot(config_dir), PlannedTask(id="t", title="T", instructions="I"), "", None
    )
    assert "The task has no test; judge the diff alone." in prompt


def test_fix_task_keeps_identity_and_lists_issues_and_failed_output():
    from epochvane.agents import PlannedTask, TaskCheck, fix_task

    task = PlannedTask(
        id="task-01",
        title="Add Div",
        instructions="Add it.",
        files=("calc.go",),
        done_when="Div(1, 0) errors",
        test="go test ./...",
    )
    fixed = fix_task(
        task,
        TaskCheck(decision="fix", summary="s", issues=("fix x", "fix y")),
        Validation(passed=False, report="boom"),
    )
    assert (fixed.id, fixed.title, fixed.files, fixed.done_when, fixed.test) == (
        task.id,
        task.title,
        task.files,
        task.done_when,
        task.test,
    )
    assert fixed.instructions.startswith("Add it.")
    assert "- fix x" in fixed.instructions and "- fix y" in fixed.instructions
    assert "Test output:\nboom" in fixed.instructions
    assert (
        "Test output"
        not in fix_task(task, TaskCheck(decision="fix", summary="only"), None).instructions
    )
    assert "- only" in fix_task(task, TaskCheck(decision="fix", summary="only"), None).instructions


def test_replanner_prompt_lists_finished_replaced_and_the_reason(config_dir):
    from epochvane.agents import PlannedTask, TaskCheck, replanner_prompt

    finished = (PlannedTask(id="task-01", title="Done task", instructions="done"),)
    remaining = (PlannedTask(id="task-02", title="Wrong task", instructions="x" * 400),)
    check = TaskCheck(decision="revise", summary="the approach is wrong", issues=("use b instead",))
    prompt = replanner_prompt(_snapshot(config_dir), finished, remaining, check)
    assert "- Done task" in prompt
    assert "- Wrong task: " + "x" * 300 in prompt
    assert "the approach is wrong" in prompt
    assert "- use b instead" in prompt
    assert "- none" in replanner_prompt(_snapshot(config_dir), (), remaining, check)


def test_resolve_conflicts_task_names_each_file_and_leftovers_only_when_given():
    from epochvane.agents import resolve_conflicts_task

    task = resolve_conflicts_task("main", ("a.py", "b.py"), left=("a.py",))
    assert task.id == "update-01"
    assert task.title == "Resolve the conflicts with main"
    assert task.files == ("a.py", "b.py")
    assert (
        task.done_when
        == "No conflict markers are left in these files and both sides' intent is kept."
    )
    assert "- a.py" in task.instructions and "- b.py" in task.instructions
    assert "<<<<<<<" in task.instructions
    assert "=======" in task.instructions
    assert ">>>>>>>" in task.instructions
    assert "An earlier attempt left conflict markers" in task.instructions
    assert "both parents" in task.instructions

    plain = resolve_conflicts_task("main", ("a.py",))
    assert "- a.py" in plain.instructions
    assert "An earlier attempt left conflict markers" not in plain.instructions
    assert "<<<<<<<" in plain.instructions


def test_reviewer_prompt_for_update_checks_only_resolved_content(config_dir):
    from epochvane.agents import Validation, reviewer_prompt

    snapshot = _snapshot(config_dir)
    prompt = reviewer_prompt(snapshot, "", Validation(passed=True, report="ok"), resolved=("a.py",))
    assert "both parents" in prompt
    assert "- a.py" in prompt
    assert "resolved content" in prompt
    assert "no conflict markers" in prompt.lower()

    clean = reviewer_prompt(snapshot, "", Validation(passed=True, report="ok"), resolved=())
    assert "both parents" in clean
    assert "no conflicts" in clean

    assert "both parents" not in reviewer_prompt(snapshot, "", Validation(passed=True, report="ok"))


def test_attachments_note_is_empty_without_files():
    from epochvane.agents import attachments_note

    assert attachments_note("planner", "/attachments", ()) == ""
    assert attachments_note("implementer", "/attachments", (), sees=True) == ""


def test_attachments_note_for_planner_marks_requested_and_writes_details_into_tasks():
    from epochvane.agents import attachments_note

    note = attachments_note(
        "planner",
        "/attachments",
        ("design.png", "screenshot.png"),
        requested=frozenset({"screenshot.png"}),
    )
    assert "- /attachments/design.png" in note
    assert "- /attachments/screenshot.png (sent with the current request)" in note
    assert note.index("- /attachments/design.png") < note.index("- /attachments/screenshot.png")
    assert " (sent with the current request)" not in note.splitlines()[1]
    for phrase in ("layout", "sizes", "colours", "exact text"):
        assert phrase in note
    assert "Write into each task's instructions" in note
    assert "Never tell a task only to look at an image" in note
    assert "Never copy these images into the repository." in note


def test_attachments_note_for_reviewer_looks_but_has_no_plan_paragraph():
    from epochvane.agents import attachments_note

    note = attachments_note("reviewer", "/attachments", ("shot.png",))
    assert "- /attachments/shot.png" in note
    assert "Look at each image that matters here" in note
    assert "Claude Code's Read tool, which shows images" in note
    assert "say so plainly instead of guessing" in note
    assert "Write into each task's instructions" not in note
    assert "Never copy these images into the repository." in note


def test_attachments_note_for_builder_depends_on_sees():
    from epochvane.agents import attachments_note

    seeing = attachments_note("implementer", "/attachments", ("shot.png",), sees=True)
    assert "Look at the images your task needs with your file reading tool." in seeing
    assert "do not guess what an image shows" not in seeing

    blind = attachments_note("implementer", "/attachments", ("shot.png",))
    assert "If your model cannot see images, follow the written instructions and guidance" in blind
    assert "do not guess what an image shows" in blind

    takeover = attachments_note("takeover", "/attachments", ("shot.png",), sees=True)
    assert "Look at the images your task needs with your file reading tool." in takeover
    assert "Never copy these images into the repository." in takeover


def test_prompts_state_who_does_git_work(config_dir):
    from epochvane.agents import (
        PlannedTask,
        TaskCheck,
        checker_prompt,
        planner_prompt,
        replanner_prompt,
        reviewer_prompt,
    )

    snapshot = _snapshot(config_dir)
    planner = planner_prompt(snapshot)
    assert '"blocked"' in planner
    assert "opens pull requests" in planner
    reviewer = reviewer_prompt(snapshot, "", Validation(passed=True, report="ok"))
    assert "opens pull requests" in reviewer.lower()
    assert "never ask the builder for a git operation" in reviewer.lower()
    check = TaskCheck(decision="revise", summary="wrong", issues=("use b",))
    replanner = replanner_prompt(snapshot, (), (), check)
    assert '"blocked"' in replanner
    assert "opens pull requests" in replanner
    checker = checker_prompt(
        snapshot, PlannedTask(id="task-01", title="T", instructions="I"), "", None
    )
    assert "opens pull requests" in checker.lower()
    assert "never ask the builder for a git operation" in checker.lower()

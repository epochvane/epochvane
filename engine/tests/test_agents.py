import pytest

from epochvane.agents import (
    ReplyFormatError,
    Validation,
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


def test_parses_review():
    review = parse_review('{"approved": false, "summary": "s", "issues": ["fix x"]}')
    assert not review.approved
    assert review.issues == ("fix x",)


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

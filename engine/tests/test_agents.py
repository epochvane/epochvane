import pytest

from epochvane.agents import ReplyFormatError, Validation, parse_plan, parse_review, repair_task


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

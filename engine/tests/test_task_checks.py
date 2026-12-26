import asyncio
import json
from pathlib import Path

from epochvane.agents import PlannedTask, TaskCheck, Validation
from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore
from epochvane.models import ModelProxy
from epochvane.orchestration import RunActivities
from epochvane.orchestration.contract import CheckInput, ReplanInput, StepInput, TaskInput
from epochvane.resolution import RunResolver
from epochvane.resources import AgentRun
from epochvane.runtimes import AgentActivity, AgentReply, AgentRequest, Shell
from epochvane.sandboxes import LocalSandboxProvider, Sandbox


class _Runtime:
    def __init__(self, text: str):
        self.text = text
        self.requests = []

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        self.requests.append(request)
        return AgentReply(text=self.text)


class _LoopingRuntime:
    def __init__(self, *, runs: int | None = None, varying: bool = False, text: str = "done"):
        self.runs = runs
        self.varying = varying
        self.text = text
        self.cancelled = False
        self.count = 0

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        try:
            while self.runs is None or self.count < self.runs:
                name = f"f{self.count}" if self.varying else "a"
                self.count += 1
                await request.on_activity(
                    AgentActivity(
                        "tool",
                        "bash pytest",
                        {
                            "tool": "bash",
                            "command": "pytest",
                            "output": f"FAILED t.py::{name}",
                            "exitCode": 1,
                        },
                    )
                )
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return AgentReply(text=self.text)


async def _prepared(config_dir, origin, tmp_path, runtime):
    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    events = JsonlEventStore(tmp_path / "events")
    activities = RunActivities(
        runtimes={"scripted": runtime},
        sandboxes=LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=events,
        gateway=ModelProxy(EnvSecretResolver({}), "http://proxy"),
    )
    workspace = await activities.prepare_workspace(snapshot)
    return snapshot, activities, events, workspace


async def test_run_task_test_reports_failure_and_success(config_dir, origin, tmp_path):
    runtime = _Runtime("{}")
    snapshot, activities, events, workspace = await _prepared(config_dir, origin, tmp_path, runtime)
    failing = PlannedTask(id="task-01", title="First", instructions="Do it", test="exit 3")
    passing = PlannedTask(id="task-01", title="First", instructions="Do it", test="true")

    failed = await activities.run_task_test(
        TaskInput(snapshot=snapshot, workspace=workspace, task=failing)
    )
    passed = await activities.run_task_test(
        TaskInput(snapshot=snapshot, workspace=workspace, task=passing)
    )

    assert failed.passed is False
    assert "exit 3" in failed.report
    assert passed.passed is True
    validation = [event for event in events.read(snapshot.uid) if event.kind == "validation"]
    assert [event.step for event in validation] == ["task-01", "task-01"]
    assert "exit 3" in validation[0].message


async def test_check_task_prompts_with_only_second_task_diff(config_dir, origin, tmp_path):
    runtime = _Runtime(json.dumps({"decision": "accept", "summary": "Looks good."}))
    snapshot, activities, _events, workspace = await _prepared(
        config_dir, origin, tmp_path, runtime
    )
    second = PlannedTask(id="task-02", title="Second", instructions="Second task")

    Path(workspace.path, "first.txt").write_text("first-content\n")
    checkpoint = await activities._git.checkpoint(workspace, "epochvane: first")
    assert checkpoint is not None
    base = await activities.task_base(StepInput(snapshot=snapshot, workspace=workspace))
    assert base == checkpoint.commit

    Path(workspace.path, "second.txt").write_text("second-content\n")
    check = await activities.check_task(
        CheckInput(
            snapshot=snapshot,
            workspace=workspace,
            task=second,
            base=base,
            test=Validation(passed=True, report="$ true\nexit 0\n"),
        )
    )

    assert check == TaskCheck(decision="accept", summary="Looks good.")
    assert len(runtime.requests) == 1
    request = runtime.requests[0]
    assert request.read_only is True
    assert request.role == "reviewer"
    assert "second.txt" in request.prompt
    assert "second-content" in request.prompt
    assert "first.txt" not in request.prompt
    assert "first-content" not in request.prompt


async def test_replan_numbers_tasks_from_first(config_dir, origin, tmp_path):
    runtime = _Runtime(
        json.dumps(
            {
                "summary": "Replanned",
                "tasks": [
                    {"title": "Fourth", "instructions": "Do the fourth"},
                    {"title": "Fifth", "instructions": "Do the fifth"},
                ],
            }
        )
    )
    snapshot, activities, _events, workspace = await _prepared(
        config_dir, origin, tmp_path, runtime
    )
    plan = await activities.replan(
        ReplanInput(
            snapshot=snapshot,
            workspace=workspace,
            finished=(PlannedTask(id="task-01", title="First", instructions="Done"),),
            remaining=(PlannedTask(id="task-02", title="Old", instructions="Replace"),),
            check=TaskCheck(decision="revise", summary="Plan is wrong.", issues=["Replan"]),
            first=4,
        )
    )

    assert [task.id for task in plan.tasks] == ["task-04", "task-05"]
    assert [task.title for task in plan.tasks] == ["Fourth", "Fifth"]


async def test_watched_build_looping_is_interrupted_and_checked(config_dir, origin, tmp_path):
    runtime = _LoopingRuntime()
    snapshot, activities, events, workspace = await _prepared(config_dir, origin, tmp_path, runtime)
    task = PlannedTask(id="task-01", title="First", instructions="Do it", test="pytest")

    result = await activities.implement(
        TaskInput(snapshot=snapshot, workspace=workspace, task=task, watch=True)
    )

    assert result.task_id == "task-01"
    assert "pytest" in result.loop
    assert "t.py::a" in result.loop
    assert runtime.cancelled is True
    checks = [event for event in events.read(snapshot.uid) if event.kind == "task.check"]
    assert len(checks) == 1
    assert checks[0].step == "task-01"
    assert checks[0].message == "looping: checking"
    assert checks[0].data == {"state": "looping", "evidence": result.loop}


async def test_watched_build_with_changing_failures_finishes(config_dir, origin, tmp_path):
    runtime = _LoopingRuntime(runs=20, varying=True)
    snapshot, activities, _events, workspace = await _prepared(
        config_dir, origin, tmp_path, runtime
    )
    task = PlannedTask(id="task-01", title="First", instructions="Do it", test="pytest")

    result = await activities.implement(
        TaskInput(snapshot=snapshot, workspace=workspace, task=task, watch=True)
    )

    assert runtime.count == 20
    assert runtime.cancelled is False
    assert result.loop == ""
    assert result.summary == "done"


async def test_unwatched_build_with_repeated_failures_finishes(config_dir, origin, tmp_path):
    runtime = _LoopingRuntime(runs=20)
    snapshot, activities, _events, workspace = await _prepared(
        config_dir, origin, tmp_path, runtime
    )
    task = PlannedTask(id="task-01", title="First", instructions="Do it", test="pytest")

    result = await activities.implement(
        TaskInput(snapshot=snapshot, workspace=workspace, task=task, watch=False)
    )

    assert runtime.count == 20
    assert runtime.cancelled is False
    assert result.loop == ""
    assert result.summary == "done"

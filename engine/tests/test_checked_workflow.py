import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore
from epochvane.models import ModelProxy
from epochvane.orchestration import (
    AgentRunWorkflow,
    Decision,
    Guidance,
    Phase,
    RunActivities,
    StopRequest,
    build_worker,
    start_run,
)
from epochvane.resolution import RunResolver, RunSnapshot
from epochvane.resources import AgentRun
from epochvane.runtimes import AgentActivity, AgentReply, AgentRequest, ScriptedRuntime, Shell
from epochvane.sandboxes import LocalSandboxProvider, Sandbox

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def env():
    async with await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter
    ) as environment:
        yield environment


@pytest.fixture
def snapshot_for(config_dir):
    store = YamlConfigurationProvider(config_dir).load()

    def build(
        approvals: dict | None = None, limits: dict | None = None, roles: dict | None = None
    ) -> RunSnapshot:
        run = AgentRun(
            metadata={"name": "demo", "namespace": "epochvane", "uid": str(uuid.uuid4())},
            spec={"projectRef": "platform-ops", "objective": "Write a report"},
        )
        snapshot = RunResolver(store).resolve(run)
        resolved = {
            name: role.model_copy(update=(roles or {}).get(name, {}))
            for name, role in snapshot.roles.items()
        }
        return snapshot.model_copy(
            update={
                "approvals": snapshot.approvals.model_copy(update=approvals or {}),
                "limits": snapshot.limits.model_copy(update=limits or {}),
                "roles": resolved,
            }
        )

    return build


@pytest.fixture
def event_store(tmp_path) -> JsonlEventStore:
    return JsonlEventStore(tmp_path / "events")


@pytest.fixture
def make_worker(env, tmp_path, event_store):
    def build(runtime=None, sandboxes=None, gateway=None, client=None, git=None):
        activities = RunActivities(
            runtimes={"scripted": runtime or ScriptedRuntime()},
            sandboxes=sandboxes or LocalSandboxProvider(),
            workspaces=tmp_path / "workspaces",
            events=event_store,
            git=git,
            gateway=gateway or ModelProxy(EnvSecretResolver({}), "http://proxy"),
            heartbeat_every=timedelta(milliseconds=50),
            quiet_notice=timedelta(milliseconds=300),
        )
        return build_worker(
            client or env.client,
            activities,
            task_queue=f"test-{uuid.uuid4()}",
            max_heartbeat_throttle_interval=timedelta(milliseconds=100),
            default_heartbeat_throttle_interval=timedelta(milliseconds=100),
        )

    return build


async def answer(handle, decision_id: str, approved: bool = True):
    for _ in range(100):
        status = await handle.query(AgentRunWorkflow.status)
        if status.pending_decision and status.pending_decision.id == decision_id:
            await handle.signal(
                AgentRunWorkflow.decide, Decision(id=decision_id, approved=approved)
            )
            return status
        await asyncio.sleep(0.1)
    raise AssertionError(f"decision {decision_id} never requested")


async def result(handle):
    """Bounded result wait so a run stuck at a gate fails the test instead of hanging it."""
    try:
        return await asyncio.wait_for(handle.result(), 60)
    except TimeoutError as error:
        status = await handle.query(AgentRunWorkflow.status)
        raise AssertionError(
            f"run did not finish in time; phase={status.phase} "
            f"pending={status.pending_decision.id if status.pending_decision else None}"
        ) from error


async def wait_for(handle, decision_id: str):
    for _ in range(100):
        status = await handle.query(AgentRunWorkflow.status)
        if status.pending_decision and status.pending_decision.id == decision_id:
            return status
        await asyncio.sleep(0.1)
    raise AssertionError(f"decision {decision_id} never requested")


def kinds(event_store, snapshot, kind):
    return [e for e in event_store.read(snapshot.uid) if e.kind == kind]


ImplementerHook = Callable[[AgentRequest, Sandbox, Shell], Awaitable["AgentReply | None"]]


def failing_event(name: str) -> AgentActivity:
    return AgentActivity(
        "tool",
        "bash pytest",
        {"tool": "bash", "command": "pytest", "output": f"FAILED {name}", "exitCode": 1},
    )


def looping_first_call() -> ImplementerHook:
    seen = {"calls": 0}

    async def hook(request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply | None:
        seen["calls"] += 1
        if seen["calls"] > 1:
            return None
        while True:
            await request.on_activity(failing_event("t.py::a"))
            await asyncio.sleep(0.01)

    return hook


async def varying_failures(request: AgentRequest, sandbox: Sandbox, shell: Shell) -> None:
    for index in range(8):
        await request.on_activity(failing_event(f"t.py::test_{index}"))
        await asyncio.sleep(0.1)
    return None


class CheckingRuntime(ScriptedRuntime):
    def __init__(
        self,
        tasks,
        checks,
        replanned=None,
        *,
        implementer: ImplementerHook | None = None,
        check_session: str | None = None,
    ) -> None:
        self.tasks = tasks
        self.checks = list(checks)
        self.replanned = replanned or []
        self.steps = []
        self.requests: list[AgentRequest] = []
        self._implementer = implementer
        self._check_session = check_session

    async def run(self, request, sandbox, shell):
        self.requests.append(request)
        if self._implementer is not None and request.role == "implementer":
            reply = await self._implementer(request, sandbox, shell)
            if reply is not None:
                return reply
        if request.role == "planner":
            self.steps.append(("planner", request.prompt))
            if request.prompt.startswith(
                "You are the planner. The plan for this run turned out to be wrong"
            ):
                return AgentReply(text=json.dumps({"summary": "s", "tasks": self.replanned}))
            return AgentReply(text=json.dumps({"summary": "s", "tasks": self.tasks}))
        if request.role == "reviewer" and request.prompt.startswith(
            "You are the architect checking"
        ):
            self.steps.append("check")
            if self._check_session is not None:
                request.on_session(self._check_session)
            if self.checks:
                return AgentReply(text=json.dumps(self.checks.pop(0)))
            return AgentReply(text=json.dumps({"decision": "accept", "summary": "ok"}))
        if request.role == "reviewer":
            self.steps.append("review")
            return await super().run(request, sandbox, shell)
        self.steps.append((request.role, request.prompt))
        return await super().run(request, sandbox, shell)


def two_tasks(first_test: str = "true", second_test: str = "true"):
    return [
        {"title": "First", "instructions": "do first", "test": first_test},
        {"title": "Second", "instructions": "do second", "test": second_test},
    ]


def checked_snapshot(snapshot_for, **limits):
    return snapshot_for(
        approvals={"plan": "NotRequired", "push": "Denied"},
        limits={"check_each_task": True, **limits},
    )


def builder_prompts(runtime, role: str = "implementer"):
    return [step[1] for step in runtime.steps if isinstance(step, tuple) and step[0] == role]


def built_titles(runtime):
    titles = []
    for prompt in builder_prompts(runtime):
        for line in prompt.splitlines():
            if line.startswith("Task: "):
                titles.append(line[len("Task: ") :])
    return titles


def check_requests(runtime):
    return [
        request
        for request in runtime.requests
        if request.role == "reviewer"
        and request.prompt.startswith("You are the architect checking")
    ]


def final_review_requests(runtime):
    return [
        request
        for request in runtime.requests
        if request.role == "reviewer" and request.prompt.startswith("You are the reviewer")
    ]


async def test_fix_is_applied_before_the_second_task_starts(
    env, make_worker, snapshot_for, event_store
):
    runtime = CheckingRuntime(
        two_tasks(), [{"decision": "fix", "summary": "bad", "issues": ["use tabs"]}]
    )
    snapshot = checked_snapshot(snapshot_for)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    _first, fix, second = builder_prompts(runtime)
    assert "use tabs" in fix
    assert runtime.steps.index("check") < runtime.steps.index(("implementer", second))
    assert [
        e.data["state"] for e in kinds(event_store, snapshot, "task.check") if e.step == "task-01"
    ] == [
        "fixing",
        "accepted",
    ]


async def test_a_failing_task_test_is_not_accepted(env, make_worker, snapshot_for, event_store):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "false"}],
        [{"decision": "accept", "summary": "looks fine"}],
    )
    snapshot = checked_snapshot(snapshot_for, max_repair_rounds=0)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "check-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    checks = kinds(event_store, snapshot, "task.check")
    assert checks[0].data == {
        "state": "asked",
        "decision": "ask",
        "issues": ["the task's test fails"],
    }


async def test_a_takeover_role_finishes_when_repairs_run_out(
    env, make_worker, snapshot_for, event_store
):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "true"}],
        [{"decision": "fix", "summary": "bad", "issues": ["use tabs"]}],
    )
    base = checked_snapshot(snapshot_for, max_repair_rounds=0)
    roles = {**base.roles, "takeover": base.roles["implementer"]}
    snapshot = base.model_copy(update={"roles": roles})
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert builder_prompts(runtime, "takeover")
    assert [e.data["state"] for e in kinds(event_store, snapshot, "task.check")] == [
        "taken_over",
        "accepted",
    ]


async def test_asking_approves_and_goes_on(env, make_worker, snapshot_for):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "true"}],
        [{"decision": "fix", "summary": "bad", "issues": ["use tabs"]}],
    )
    snapshot = checked_snapshot(snapshot_for, max_repair_rounds=0)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "check-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED


async def test_asking_guidance_reaches_the_next_build(env, make_worker, snapshot_for):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "true"}],
        [{"decision": "fix", "summary": "bad", "issues": ["use tabs"]}],
    )
    snapshot = checked_snapshot(snapshot_for, max_repair_rounds=0)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "check-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Use the helper in util.py"))
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert "Use the helper in util.py" in builder_prompts(runtime)[-1]


async def test_asking_reject_ends_in_failed(env, make_worker, snapshot_for):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "true"}],
        [{"decision": "fix", "summary": "bad", "issues": ["use tabs"]}],
    )
    snapshot = checked_snapshot(snapshot_for, max_repair_rounds=0)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "check-1", approved=False)
        status = await result(handle)

    assert status.phase == Phase.FAILED


async def test_stop_while_a_check_decision_is_pending(env, make_worker, snapshot_for):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "true"}],
        [{"decision": "fix", "summary": "bad", "issues": ["use tabs"]}],
    )
    snapshot = checked_snapshot(snapshot_for, max_repair_rounds=0)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "check-1")
        await handle.signal(AgentRunWorkflow.stop, StopRequest())
        status = await result(handle)

    assert status.phase == Phase.STOPPED


async def test_a_revise_replans_only_the_unfinished_tasks(
    env, make_worker, snapshot_for, event_store
):
    runtime = CheckingRuntime(
        [
            {"title": "A", "instructions": "do a", "test": "true"},
            {"title": "B", "instructions": "do b", "test": "true"},
            {"title": "C", "instructions": "do c", "test": "true"},
        ],
        [
            {"decision": "accept", "summary": "ok"},
            {"decision": "revise", "summary": "wrong plan", "issues": ["rethink"]},
        ],
        replanned=[
            {"title": "D", "instructions": "do d", "test": "true"},
            {"title": "E", "instructions": "do e", "test": "true"},
        ],
    )
    snapshot = checked_snapshot(snapshot_for)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert built_titles(runtime) == ["A", "B", "D", "E"]
    plan_events = kinds(event_store, snapshot, "plan")
    assert plan_events[-1].step == "plan-2"
    assert plan_events[-1].data["tasks"] == [
        {"id": "task-01", "title": "A", "done": True},
        {"id": "task-04", "title": "D", "done": False},
        {"id": "task-05", "title": "E", "done": False},
    ]
    assert "- A" in builder_prompts(runtime, "planner")[-1]
    assert status.total_tasks == 3
    assert status.completed_tasks == 3


async def test_a_revised_plan_waits_for_approval_when_plan_approval_is_required(
    env, make_worker, snapshot_for
):
    runtime = CheckingRuntime(
        [
            {"title": "A", "instructions": "do a", "test": "true"},
            {"title": "B", "instructions": "do b", "test": "true"},
            {"title": "C", "instructions": "do c", "test": "true"},
        ],
        [
            {"decision": "accept", "summary": "ok"},
            {"decision": "revise", "summary": "wrong plan", "issues": ["rethink"]},
        ],
        replanned=[
            {"title": "D", "instructions": "do d", "test": "true"},
            {"title": "E", "instructions": "do e", "test": "true"},
        ],
    )
    snapshot = snapshot_for(
        approvals={"plan": "Required", "push": "Denied"}, limits={"check_each_task": True}
    )
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "plan-1")
        await answer(handle, "plan-2", approved=False)
        status = await result(handle)

    assert status.phase == Phase.REJECTED
    assert built_titles(runtime) == ["A", "B"]


async def test_a_revise_with_no_plan_revisions_asks_the_operator(
    env, make_worker, snapshot_for, event_store
):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "true"}],
        [{"decision": "revise", "summary": "wrong plan", "issues": ["rethink"]}],
    )
    snapshot = checked_snapshot(snapshot_for, max_plan_revisions=0)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        pending = await answer(handle, "check-1")
        status = await result(handle)

    assert pending.pending_decision is not None
    assert pending.pending_decision.id == "check-1"
    assert status.phase == Phase.COMPLETED
    assert len(kinds(event_store, snapshot, "plan")) == 1


async def test_without_check_each_task_runs_behave_as_before(
    env, make_worker, snapshot_for, event_store
):
    runtime = CheckingRuntime(two_tasks(), [])
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert len(builder_prompts(runtime)) == 2
    assert runtime.steps.count("review") == 1
    assert not kinds(event_store, snapshot, "task.check")


async def test_a_looping_builder_is_interrupted_and_checked(
    env, make_worker, snapshot_for, event_store
):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "true"}],
        [
            {"decision": "fix", "summary": "bad", "issues": ["use tabs"]},
            {"decision": "accept", "summary": "ok"},
        ],
        implementer=looping_first_call(),
    )
    snapshot = checked_snapshot(snapshot_for, max_repeated_test_runs=3)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    checks = check_requests(runtime)
    assert len(checks) == 2
    assert "looping" in checks[0].prompt
    assert "t.py::a" in checks[0].prompt
    task_checks = [
        event for event in kinds(event_store, snapshot, "task.check") if event.step == "task-01"
    ]
    assert [event.data["state"] for event in task_checks] == ["looping", "fixing", "accepted"]
    looping = [event for event in task_checks if event.data["state"] == "looping"]
    assert len(looping) == 1
    assert looping[0].message == "looping: checking"
    assert len([r for r in runtime.requests if r.role == "implementer"]) == 2


async def test_a_slow_builder_whose_failures_change_is_not_looping(
    env, make_worker, snapshot_for, event_store
):
    runtime = CheckingRuntime(two_tasks(), [], implementer=varying_failures)
    snapshot = checked_snapshot(snapshot_for, max_repeated_test_runs=3)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert not [
        event
        for event in kinds(event_store, snapshot, "task.check")
        if event.data["state"] == "looping"
    ]
    assert len(builder_prompts(runtime)) == 2


async def test_the_final_review_starts_in_a_new_session(
    env, make_worker, snapshot_for, event_store
):
    summaries = ("check-summary-alpha", "check-summary-beta")
    runtime = CheckingRuntime(
        two_tasks(),
        [
            {"decision": "accept", "summary": summaries[0]},
            {"decision": "accept", "summary": summaries[1]},
        ],
        check_session="ses-check",
    )
    snapshot = checked_snapshot(snapshot_for)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert len(check_requests(runtime)) == 2
    reviews = final_review_requests(runtime)
    assert len(reviews) == 1
    assert reviews[0].session_id is None
    for summary in summaries:
        assert summary not in reviews[0].prompt


async def test_a_second_check_of_the_same_task_starts_without_a_session(
    env, make_worker, snapshot_for, event_store
):
    runtime = CheckingRuntime(
        [{"title": "First", "instructions": "do first", "test": "true"}],
        [
            {"decision": "fix", "summary": "bad", "issues": ["use tabs"]},
            {"decision": "accept", "summary": "ok"},
        ],
        implementer=looping_first_call(),
        check_session="ses-check",
    )
    snapshot = checked_snapshot(snapshot_for, max_repeated_test_runs=3)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    checks = check_requests(runtime)
    assert len(checks) == 2
    assert [request.session_id for request in checks] == [None, None]

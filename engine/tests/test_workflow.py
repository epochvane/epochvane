import asyncio
import json
import subprocess
import uuid
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
from temporalio import activity
from temporalio.client import WorkflowFailureError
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
from epochvane.runtimes import (
    AgentActivity,
    AgentReply,
    FailureKind,
    RuntimeFailure,
    ScriptedRuntime,
)
from epochvane.sandboxes import LocalSandboxProvider
from epochvane.scm import GitError

pytestmark = pytest.mark.asyncio(loop_scope="module")


class RecordingSandboxes(LocalSandboxProvider):
    def __init__(self) -> None:
        self.requests = []

    async def claim(self, request):
        self.requests.append(request)
        return await super().claim(request)


class ProxyCallingRuntime(ScriptedRuntime):
    def __init__(self, proxy: ModelProxy) -> None:
        self.proxy = proxy
        self.tokens = []

    async def run(self, request, sandbox, shell):
        self.tokens.append(request.token)
        await request.on_activity(AgentActivity("text", f"my key is {request.token}"))
        transport = httpx.ASGITransport(app=self.proxy.app)
        async with httpx.AsyncClient(transport=transport) as client:
            headers = {"Authorization": f"Bearer {request.token}"}
            response = await client.get(f"{request.endpoint}/models", headers=headers)
        assert response.status_code == 200
        reply = await super().run(request, sandbox, shell)
        if request.role == "implementer":
            return AgentReply(text=f"{reply.text}, token {request.token}")
        return reply


class RecordingRuntime(ScriptedRuntime):
    def __init__(self) -> None:
        self.prompts: dict[str, list[str]] = {}

    async def run(self, request, sandbox, shell):
        self.prompts.setdefault(request.role, []).append(request.prompt)
        return await super().run(request, sandbox, shell)


class StallingRuntime(RecordingRuntime):
    def __init__(self, role: str) -> None:
        super().__init__()
        self.role = role
        self.stalled = asyncio.Event()

    async def run(self, request, sandbox, shell):
        if request.role == self.role and not self.stalled.is_set():
            self.prompts.setdefault(request.role, []).append(request.prompt)
            self.stalled.set()
            await asyncio.Event().wait()
        return await super().run(request, sandbox, shell)


class SkepticalRuntime(ScriptedRuntime):
    def __init__(self, rejections: int) -> None:
        self.rejections = rejections

    async def run(self, request, sandbox, shell):
        if request.role == "reviewer" and self.rejections:
            self.rejections -= 1
            return AgentReply(
                text=json.dumps({"approved": False, "summary": "no", "issues": ["x"]})
            )
        return await super().run(request, sandbox, shell)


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
    def build(runtime=None, sandboxes=None, gateway=None, client=None):
        activities = RunActivities(
            runtimes={"scripted": runtime or ScriptedRuntime()},
            sandboxes=sandboxes or LocalSandboxProvider(),
            workspaces=tmp_path / "workspaces",
            events=event_store,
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


def branch_files(origin, branch: str) -> list[str]:
    result = subprocess.run(
        ["git", "-C", origin, "ls-tree", "--name-only", branch], capture_output=True, text=True
    )
    return result.stdout.split()


async def test_full_run_publishes_branch(env, make_worker, snapshot_for, origin, event_store):
    snapshot = snapshot_for()
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        pending = await answer(handle, "plan-1")
        assert "Write report" in pending.pending_decision.summary
        await answer(handle, "publish-1")
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    assert status.review.approved
    assert [r.task_id for r in status.results] == ["task-01"]
    assert status.publication.pushed
    assert status.publication.branch == snapshot.branch
    assert "EPOCHVANE.md" in branch_files(origin, snapshot.branch)

    events = event_store.read(snapshot.uid)
    assert [e.seq for e in events] == list(range(1, len(events) + 1))
    phases = [e.message for e in events if e.kind == "phase"]
    assert phases[0] == "Planning"
    assert phases[-1] == "Completed"
    kinds = {e.kind for e in events}
    assert {"decision.requested", "decision.answered", "agent.tool", "validation"} <= kinds
    assert "review" not in kinds or any(e.role == "reviewer" for e in events)
    assert any(e.kind == "publication" for e in events)

    [checkpoint] = [e for e in events if e.kind == "checkpoint"]
    assert checkpoint.step == "task-01"
    assert checkpoint.message.startswith("1 file changed (+")
    assert checkpoint.data["ref"] == "refs/epochvane/checkpoint"
    assert [f["path"] for f in checkpoint.data["files"]] == ["EPOCHVANE.md"]
    git_dir = checkpoint.data["gitDir"]
    commit = checkpoint.data["commit"]
    tree = ["git", "--git-dir", git_dir, "rev-parse", f"{commit}^{{tree}}"]
    published = ["git", "--git-dir", git_dir, "rev-parse", f"{snapshot.branch}^{{tree}}"]
    run = {"capture_output": True, "text": True, "check": True}
    assert subprocess.run(tree, **run).stdout == subprocess.run(published, **run).stdout


async def test_rejected_plan_stops_run(env, make_worker, snapshot_for):
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot_for(), worker.task_queue)
        await answer(handle, "plan-1", approved=False)
        status = await handle.result()

    assert status.phase == Phase.REJECTED
    assert status.results == ()


async def test_review_rejection_triggers_repair(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    async with make_worker(SkepticalRuntime(rejections=1)) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    assert status.repair_round == 1
    assert [r.task_id for r in status.results] == ["task-01", "repair-01"]
    assert status.publication is None


async def test_exhausted_repairs_ask_and_rejecting_fails_the_run(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired"}, limits={"max_repair_rounds": 0})
    async with make_worker(SkepticalRuntime(rejections=5)) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        pending = await answer(handle, "repairs-1", approved=False)
        status = await handle.result()

    assert "still not approved" in pending.pending_decision.summary
    assert status.phase == Phase.FAILED
    assert not status.review.approved


async def test_approving_more_repairs_repairs_again(env, make_worker, snapshot_for):
    approvals = {"plan": "NotRequired", "push": "Denied"}
    snapshot = snapshot_for(approvals=approvals, limits={"max_repair_rounds": 0})
    async with make_worker(SkepticalRuntime(rejections=1)) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "repairs-1")
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "repair-01"]


async def test_guidance_when_repairs_run_out_steers_the_next_repair(env, make_worker, snapshot_for):
    runtime = type("Both", (SkepticalRuntime, RecordingRuntime), {})(rejections=1)
    runtime.prompts = {}
    approvals = {"plan": "NotRequired", "push": "Denied"}
    snapshot = snapshot_for(approvals=approvals, limits={"max_repair_rounds": 0})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "repairs-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Use the helper in util.py"))
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "steer-01"]
    assert "Use the helper in util.py" in runtime.prompts["implementer"][-1]


async def test_a_takeover_role_finishes_when_repairs_run_out(
    env, make_worker, snapshot_for, event_store
):
    runtime = RecordingRuntime()
    skeptic = SkepticalRuntime(rejections=1)

    class Runtime(ScriptedRuntime):
        async def run(self, request, sandbox, shell):
            runtime.prompts.setdefault(request.role, []).append(request.prompt)
            return await skeptic.run(request, sandbox, shell)

    approvals = {"plan": "NotRequired", "push": "Denied"}
    base = snapshot_for(approvals=approvals, limits={"max_repair_rounds": 0})
    roles = {**base.roles, "takeover": base.roles["implementer"]}
    snapshot = base.model_copy(update={"roles": roles})
    async with make_worker(Runtime()) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "takeover"]
    [prompt] = runtime.prompts["takeover"]
    assert "ran out of repair rounds" in prompt and "- x" in prompt
    events = event_store.read(snapshot.uid)
    [takeover] = [e for e in events if e.kind == "takeover"]
    assert takeover.data["issues"] == ["x"]
    checkpoints = {e.step: e.role for e in events if e.kind == "checkpoint"}
    assert checkpoints.get("takeover") == "takeover"


async def test_start_is_idempotent(env, make_worker, snapshot_for):
    snapshot = snapshot_for()
    async with make_worker() as worker:
        first = await start_run(env.client, snapshot, worker.task_queue)
        second = await start_run(env.client, snapshot, worker.task_queue)
        assert first.result_run_id == second.result_run_id
        await first.terminate()


async def test_sandboxes_get_the_git_dir_read_only(env, make_worker, snapshot_for, tmp_path):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    sandboxes = RecordingSandboxes()
    async with make_worker(sandboxes=sandboxes) as worker:
        await (await start_run(env.client, snapshot, worker.task_queue)).result()

    git_dir = str(tmp_path / "workspaces" / f"{snapshot.uid}.git")
    assert sandboxes.requests
    assert all(r.read_only_paths == (git_dir,) for r in sandboxes.requests)


async def test_legacy_workspace_fails_the_run_without_retrying(
    env, make_worker, snapshot_for, tmp_path
):
    snapshot = snapshot_for()
    (tmp_path / "workspaces" / snapshot.uid / ".git").mkdir(parents=True)
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        with pytest.raises(WorkflowFailureError):
            await handle.result()
    attempts = [
        event
        async for event in handle.fetch_history_events()
        if event.HasField("activity_task_started_event_attributes")
    ]
    assert len(attempts) == 1


async def test_model_credentials_never_reach_history_or_events(
    env, make_worker, snapshot_for, event_store
):
    key = "sk-history-secret-key-0123456789"
    seen = []

    def upstream(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"data": []})

    secrets = EnvSecretResolver({"MODEL_CREDENTIALS_API_KEY": key})
    proxy = ModelProxy(secrets, "http://proxy", transport=httpx.MockTransport(upstream))
    runtime = ProxyCallingRuntime(proxy)
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    async with make_worker(runtime, gateway=proxy) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        assert (await handle.result()).phase == Phase.COMPLETED

    assert seen and set(seen) == {f"Bearer {key}"}
    assert len(set(runtime.tokens)) == len(runtime.tokens) >= 3
    history = b"".join([event.SerializeToString() async for event in handle.fetch_history_events()])
    events = "".join(event.model_dump_json() for event in event_store.read(snapshot.uid))
    for secret in (key, *runtime.tokens):
        assert secret.encode() not in history
        assert secret not in events
    assert "my key is [redacted]" in events


async def wait_for(handle, decision_id: str):
    for _ in range(100):
        status = await handle.query(AgentRunWorkflow.status)
        if status.pending_decision and status.pending_decision.id == decision_id:
            return status
        await asyncio.sleep(0.1)
    raise AssertionError(f"decision {decision_id} never requested")


async def test_guidance_at_the_plan_gate_revises_the_plan(
    env, make_worker, snapshot_for, event_store
):
    runtime = RecordingRuntime()
    snapshot = snapshot_for(approvals={"push": "Denied"})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "plan-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Use British spelling"))
        status = await answer(handle, "plan-2")
        assert status.plan_revision == 2
        assert (await handle.result()).phase == Phase.COMPLETED

    planner, implementer = runtime.prompts["planner"], runtime.prompts["implementer"]
    assert "Use British spelling" not in planner[0]
    assert "Use British spelling" in planner[1]
    assert all("Use British spelling" in prompt for prompt in implementer)
    events = event_store.read(snapshot.uid)
    assert events[0].kind == "request" and events[0].message == "Write a report"
    answers = [e.message for e in events if e.kind == "decision.answered"]
    assert answers == ["revised", "approved"]


async def test_interrupt_restarts_the_running_step_with_guidance(
    env, make_worker, snapshot_for, event_store
):
    runtime = StallingRuntime("implementer")
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await asyncio.wait_for(runtime.stalled.wait(), 10)
        guidance = Guidance(text="Write it in Markdown", interrupt=True, client_message_id="c1")
        await handle.signal(AgentRunWorkflow.guide, guidance)
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    first, retried = runtime.prompts["implementer"][:2]
    assert "Write it in Markdown" not in first
    assert "Write it in Markdown" in retried
    kinds = [e.kind for e in event_store.read(snapshot.uid)]
    assert "interrupted" in kinds
    guidance_event = next(e for e in event_store.read(snapshot.uid) if e.kind == "guidance")
    assert guidance_event.data == {"clientMessageId": "c1", "interrupt": True}


async def test_an_interrupt_continues_the_steps_session_with_the_guidance(
    env, make_worker, snapshot_for
):
    started = asyncio.Event()

    async def working(request):
        request.on_session("ses-7")
        started.set()
        await asyncio.Event().wait()

    runtime = Scripted("implementer", working)
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await asyncio.wait_for(started.wait(), 10)
        guidance = Guidance(text="Don't touch the schema", interrupt=True)
        await handle.signal(AgentRunWorkflow.guide, guidance)
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    first, steered = runtime.requests[:2]
    assert first.session_id is None
    assert steered.session_id == "ses-7"
    assert "interrupted you with new guidance" in steered.prompt
    assert "Don't touch the schema" in steered.prompt
    assert "final answer now" not in steered.prompt


async def test_guidance_that_interrupted_planning_does_not_revise_the_plan_again(
    env, make_worker, snapshot_for, event_store
):
    started = asyncio.Event()

    async def working(request):
        request.on_session("ses-8")
        started.set()
        await asyncio.Event().wait()

    runtime = Scripted("planner", working)
    snapshot = snapshot_for(approvals={"push": "Denied"})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await asyncio.wait_for(started.wait(), 10)
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Be brief", interrupt=True))
        status = await answer(handle, "plan-1")
        assert status.plan_revision == 1
        assert (await handle.result()).phase == Phase.COMPLETED

    answers = [e.message for e in event_store.read(snapshot.uid) if e.kind == "decision.answered"]
    assert answers == ["approved"]


async def test_stop_ends_a_running_step(env, make_worker, snapshot_for):
    runtime = StallingRuntime("planner")
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot_for(), worker.task_queue)
        await asyncio.wait_for(runtime.stalled.wait(), 10)
        await handle.signal(AgentRunWorkflow.stop, StopRequest())
        status = await handle.result()

    assert status.phase == Phase.STOPPED
    assert status.results == ()


async def test_stop_at_a_gate(env, make_worker, snapshot_for):
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot_for(), worker.task_queue)
        await wait_for(handle, "plan-1")
        await handle.signal(AgentRunWorkflow.stop, StopRequest())
        assert (await handle.result()).phase == Phase.STOPPED


async def test_guidance_at_the_publish_gate_applies_feedback_before_publishing(
    env, make_worker, snapshot_for, origin
):
    runtime = RecordingRuntime()
    snapshot = snapshot_for(approvals={"plan": "NotRequired"})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "publish-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Add a changelog entry"))
        await answer(handle, "publish-2")
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "feedback-01"]
    assert "Add a changelog entry" in runtime.prompts["implementer"][-1]
    assert status.publication.pushed


async def test_unopened_change_request_is_reported(
    env, make_worker, snapshot_for, origin, event_store, monkeypatch
):
    async def refuse(*_args, **_kwargs):
        raise GitError("glab failed: no GitLab Projects found from remotes")

    monkeypatch.setattr("epochvane.orchestration.activities.open_pull_request", refuse)
    snapshot = snapshot_for()
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "plan-1")
        await answer(handle, "publish-1")
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    assert status.publication.pushed
    assert status.publication.url is None
    assert "no GitLab Projects" in status.publication.error
    assert "EPOCHVANE.md" in branch_files(origin, snapshot.branch)
    assert any(
        e.kind == "publication" and "not opened" in e.message
        for e in event_store.read(snapshot.uid)
    )


class Scripted(ScriptedRuntime):
    def __init__(self, role: str, *behaviours) -> None:
        self.role = role
        self.behaviours = list(behaviours)
        self.requests = []

    async def run(self, request, sandbox, shell):
        if request.role == self.role:
            self.requests.append(request)
            if self.behaviours and (reply := await self.behaviours.pop(0)(request)):
                return reply
        return await super().run(request, sandbox, shell)


async def stall(request):
    request.on_session("ses-1")
    await asyncio.Event().wait()


async def empty(request):
    request.on_session("ses-1")
    return AgentReply(text="", session_id="ses-1")


async def forbidden(request):
    request.on_session("ses-1")
    raise RuntimeFailure(
        "opencode error: APIError: forbidden (status 403)",
        FailureKind.MODEL_ERROR,
        retryable=False,
        diagnostic=f"stderr (tail):\nrequest failed with apiKey {request.token}",
    )


def alive_for(seconds: float):
    async def behave(request):
        for _ in range(int(seconds / 0.1)):
            await asyncio.sleep(0.1)
            request.liveness.saw_output()

    return behave


def chatty_proxy(proxy: ModelProxy, seconds: float):
    async def behave(request):
        transport = httpx.ASGITransport(app=proxy.app)
        headers = {"Authorization": f"Bearer {request.token}"}
        async with httpx.AsyncClient(transport=transport) as client:
            for _ in range(int(seconds / 0.2)):
                await client.get(f"{request.endpoint}/models", headers=headers)
                await asyncio.sleep(0.2)

    return behave


def kinds(event_store, snapshot, kind):
    return [e for e in event_store.read(snapshot.uid) if e.kind == kind]


FAST_STALL = {"planner": {"stall_timeout": timedelta(seconds=1)}}
UNATTENDED = {"plan": "NotRequired", "push": "Denied"}


async def test_a_stalled_step_resumes_its_session(env, make_worker, snapshot_for, event_store):
    runtime = Scripted("planner", stall)
    snapshot = snapshot_for(approvals=UNATTENDED, roles=FAST_STALL)
    async with make_worker(runtime) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    first, resumed = runtime.requests
    assert first.session_id is None
    assert resumed.session_id == "ses-1"
    assert "Continue from where you left off" in resumed.prompt
    [retrying] = kinds(event_store, snapshot, "agent.retrying")
    assert retrying.data["failure"] == "timeout"
    assert retrying.data["attempt"] == 1
    assert retrying.data["resumed"] is True
    assert "stalled" in retrying.message and "attempt 2" in retrying.message


async def test_slow_but_alive_steps_are_never_retried(env, make_worker, snapshot_for, event_store):
    runtime = Scripted("planner", alive_for(3))
    snapshot = snapshot_for(approvals=UNATTENDED, roles=FAST_STALL)
    async with make_worker(runtime) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    assert len(runtime.requests) == 1
    assert not kinds(event_store, snapshot, "agent.retrying")


async def test_model_traffic_keeps_a_silent_step_alive_and_visible(
    env, make_worker, snapshot_for, event_store
):
    upstream = httpx.MockTransport(lambda _: httpx.Response(200, json={"data": []}))
    proxy = ModelProxy(EnvSecretResolver({}), "http://proxy", transport=upstream)
    runtime = Scripted("planner", chatty_proxy(proxy, 3))
    snapshot = snapshot_for(approvals=UNATTENDED, roles=FAST_STALL)
    async with make_worker(runtime, gateway=proxy) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    assert len(runtime.requests) == 1
    thinking = kinds(event_store, snapshot, "agent.thinking")
    assert thinking and all("model traffic" in e.message for e in thinking)


async def test_an_empty_reply_is_nudged_for_a_final_answer_in_the_same_session(
    env, make_worker, snapshot_for, event_store
):
    runtime = Scripted("planner", empty)
    snapshot = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    assert runtime.requests[1].session_id == "ses-1"
    assert "Give your final answer now" in runtime.requests[1].prompt
    [retrying] = kinds(event_store, snapshot, "agent.retrying")
    assert retrying.data["failure"] == "empty_reply"


async def test_recovery_events_name_the_task_not_the_activity(
    env, make_worker, snapshot_for, event_store
):
    runtime = Scripted("implementer", stall)
    roles = {"implementer": {"stall_timeout": timedelta(seconds=1)}}
    snapshot = snapshot_for(approvals=UNATTENDED, roles=roles)
    async with make_worker(runtime) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    [retrying] = kinds(event_store, snapshot, "agent.retrying")
    assert retrying.step.startswith("task-")


async def test_a_worker_shutdown_mid_step_is_an_infrastructure_failure(
    env, make_worker, snapshot_for, event_store, monkeypatch
):
    shutting_down = iter([True])
    monkeypatch.setattr(activity, "is_worker_shutdown", lambda: next(shutting_down, False))
    runtime = Scripted("planner", empty)
    snapshot = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    [retrying] = kinds(event_store, snapshot, "agent.retrying")
    assert retrying.data["failure"] == "infrastructure"
    assert retrying.data["resumed"] is True
    assert "worker shut down" in retrying.message


async def test_a_lost_attempt_is_announced_when_its_retry_starts(
    env, make_worker, snapshot_for, event_store, monkeypatch
):
    from epochvane.orchestration import activities

    lost = iter([{"detail": "", "session": "ses-1"}])
    monkeypatch.setattr(activities, "_previous_attempt", lambda: next(lost, {}))
    runtime = Scripted("planner")
    snapshot = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    assert runtime.requests[0].session_id == "ses-1"
    [retrying] = kinds(event_store, snapshot, "agent.retrying")
    assert retrying.data["lost"] is True and retrying.data["resumed"] is True
    assert retrying.step == "plan"


async def failure_gate(handle, decision_id: str = "failure-1"):
    status = await wait_for(handle, decision_id)
    assert status.phase == Phase.AWAITING_DECISION
    assert status.pending_decision.kind == "failure"
    return status


async def test_a_hard_failure_opens_a_gate_and_retry_succeeds(
    env, make_worker, snapshot_for, event_store
):
    runtime = Scripted("planner", forbidden)
    snapshot = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        status = await failure_gate(handle)
        failure = status.pending_decision.failure
        assert (failure.kind, failure.step, failure.role) == ("model_error", "plan", "planner")
        assert failure.model == "local-planner"
        assert status.failure == failure
        assert status.pending_decision.models == ("local-coder",)
        await handle.signal(AgentRunWorkflow.decide, Decision(id="failure-1", approved=True))
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    assert status.failure is None
    assert len(runtime.requests) == 2
    assert runtime.requests[1].session_id == "ses-1"
    [failed] = kinds(event_store, snapshot, "agent.failed")
    assert failed.data["failure"] == "model_error" and failed.data["retryable"] is False
    answers = [e.message for e in kinds(event_store, snapshot, "decision.answered")]
    assert answers == ["retry"]


async def test_diagnostics_are_redacted_everywhere(env, make_worker, snapshot_for, event_store):
    runtime = Scripted("planner", forbidden)
    snapshot = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        status = await failure_gate(handle)
        await handle.signal(AgentRunWorkflow.decide, Decision(id="failure-1", approved=False))
        await handle.result()

    token = runtime.requests[0].token
    assert token and "apiKey [redacted]" in status.pending_decision.failure.diagnostic
    history = b"".join([event.SerializeToString() async for event in handle.fetch_history_events()])
    events = "".join(event.model_dump_json() for event in event_store.read(snapshot.uid))
    assert token.encode() not in history
    assert token not in events
    assert "apiKey [redacted]" in events


async def test_abandoning_a_failure_ends_in_a_reconciled_failed_status(
    env, make_worker, snapshot_for, event_store
):
    runtime = Scripted("planner", forbidden)
    snapshot = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await failure_gate(handle)
        await handle.signal(AgentRunWorkflow.decide, Decision(id="failure-1", approved=False))
        status = await handle.result()
        assert await handle.query(AgentRunWorkflow.status) == status

    assert status.phase == Phase.FAILED
    assert status.pending_decision is None
    assert status.failure.kind == "model_error"
    assert "forbidden" in status.failure.message
    phases = [e.message for e in kinds(event_store, snapshot, "phase")]
    assert phases[-1] == "Failed"


async def test_retry_with_a_permitted_model_switches_the_role(
    env, make_worker, snapshot_for, event_store
):
    runtime = Scripted("planner", forbidden)
    snapshot = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await failure_gate(handle)
        refused = Decision(id="failure-1", approved=True, model="not-in-profile")
        await handle.signal(AgentRunWorkflow.decide, refused)
        for _ in range(100):
            if kinds(event_store, snapshot, "decision.refused"):
                break
            await asyncio.sleep(0.1)
        status = await failure_gate(handle)
        assert len(runtime.requests) == 1
        switched = Decision(id="failure-1", approved=True, model="local-coder")
        await handle.signal(AgentRunWorkflow.decide, switched)
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    assert runtime.requests[1].model.model == "coder"
    assert status.models == {"planner": "local-coder"}
    [refusal] = kinds(event_store, snapshot, "decision.refused")
    assert "not-in-profile is not permitted" in refusal.message
    answers = [e.message for e in kinds(event_store, snapshot, "decision.answered")]
    assert answers == ["retry with local-coder"]


async def test_guidance_at_a_failure_gate_reaches_the_retried_step(
    env, make_worker, snapshot_for, event_store
):
    runtime = Scripted("planner", forbidden)
    snapshot = snapshot_for(approvals={"push": "Denied"})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await failure_gate(handle)
        steer = Guidance(text="Use British spelling", interrupt=True)
        await handle.signal(AgentRunWorkflow.guide, steer)
        status = await failure_gate(handle)
        await handle.signal(AgentRunWorkflow.decide, Decision(id="failure-1", approved=True))
        status = await answer(handle, "plan-1")
        assert status.plan_revision == 1
        assert (await handle.result()).phase == Phase.COMPLETED

    assert "Use British spelling" in runtime.requests[1].prompt


async def test_a_fallback_model_is_tried_before_the_gate(
    env, make_worker, snapshot_for, event_store
):
    runtime = Scripted("planner", forbidden)
    roles = {"planner": {"fallback": "local-coder"}}
    snapshot = snapshot_for(approvals=UNATTENDED, roles=roles)
    async with make_worker(runtime) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    assert [r.model.model for r in runtime.requests] == ["planner", "coder"]
    assert runtime.requests[1].session_id == "ses-1"
    assert status.models == {}
    fallback = [e for e in kinds(event_store, snapshot, "agent.retrying") if "fallback" in e.data]
    assert fallback and fallback[0].data["fallback"] == "local-coder"


async def test_an_exhausted_run_budget_asks_instead_of_terminating(
    env, make_worker, snapshot_for, event_store
):
    runtime = Scripted("planner", alive_for(2))
    snapshot = snapshot_for(approvals=UNATTENDED, limits={"max_run_duration": timedelta(seconds=1)})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        status = await wait_for(handle, "budget-1")
        assert status.pending_decision.kind == "budget"
        assert status.failure.step == "budget"
        await handle.signal(AgentRunWorkflow.decide, Decision(id="budget-1", approved=True))
        status = await handle.result()

    assert status.phase == Phase.COMPLETED
    answers = [e.message for e in kinds(event_store, snapshot, "decision.answered")]
    assert answers[0] == "continue"


async def garbled(request):
    request.on_session("ses-1")
    return AgentReply(text="I think the plan is fine", session_id="ses-1")


async def test_a_repeatedly_unparseable_reply_opens_the_gate(
    make_worker, snapshot_for, event_store
):
    runtime = Scripted("planner", garbled, garbled, garbled)
    snapshot = snapshot_for(approvals=UNATTENDED)
    fresh = await WorkflowEnvironment.start_time_skipping(data_converter=pydantic_data_converter)
    async with fresh, make_worker(runtime, client=fresh.client) as worker:
        handle = await start_run(fresh.client, snapshot, worker.task_queue)
        await fresh.sleep(timedelta(minutes=1))
        status = await failure_gate(handle)
        assert status.failure.kind == "invalid_reply"
        await handle.signal(AgentRunWorkflow.decide, Decision(id="failure-1", approved=True))
        assert (await handle.result()).phase == Phase.COMPLETED

    assert len(runtime.requests) == 4
    assert "could not be used" in runtime.requests[1].prompt
    assert [e.data["failure"] for e in kinds(event_store, snapshot, "agent.retrying")] == [
        "invalid_reply",
        "invalid_reply",
    ]


async def test_the_plan_and_its_tasks_are_shown_without_an_approval(
    env, make_worker, snapshot_for, event_store
):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    async with make_worker() as worker:
        await (await start_run(env.client, snapshot, worker.task_queue)).result()

    [plan] = kinds(event_store, snapshot, "plan")
    assert plan.step == "plan-1"
    assert plan.data["tasks"] and all({"id", "title"} <= set(t) for t in plan.data["tasks"])
    assert not kinds(event_store, snapshot, "decision.requested")

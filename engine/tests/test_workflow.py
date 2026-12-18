import asyncio
import json
import subprocess
import uuid
from datetime import timedelta

import httpx
import pytest
import pytest_asyncio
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
from epochvane.runtimes import AgentActivity, AgentReply, ScriptedRuntime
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

    def build(approvals: dict | None = None, limits: dict | None = None) -> RunSnapshot:
        run = AgentRun(
            metadata={"name": "demo", "namespace": "epochvane", "uid": str(uuid.uuid4())},
            spec={"projectRef": "platform-ops", "objective": "Write a report"},
        )
        snapshot = RunResolver(store).resolve(run)
        return snapshot.model_copy(
            update={
                "approvals": snapshot.approvals.model_copy(update=approvals or {}),
                "limits": snapshot.limits.model_copy(update=limits or {}),
            }
        )

    return build


@pytest.fixture
def event_store(tmp_path) -> JsonlEventStore:
    return JsonlEventStore(tmp_path / "events")


@pytest.fixture
def make_worker(env, tmp_path, event_store):
    def build(runtime=None, sandboxes=None, gateway=None):
        activities = RunActivities(
            runtimes={"scripted": runtime or ScriptedRuntime()},
            sandboxes=sandboxes or LocalSandboxProvider(),
            workspaces=tmp_path / "workspaces",
            events=event_store,
            gateway=gateway or ModelProxy(EnvSecretResolver({}), "http://proxy"),
            heartbeat_every=timedelta(milliseconds=50),
        )
        return build_worker(
            env.client,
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


async def test_exhausted_repairs_fail_run(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired"}, limits={"max_repair_rounds": 0})
    async with make_worker(SkepticalRuntime(rejections=5)) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.FAILED
    assert not status.review.approved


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

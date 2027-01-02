import asyncio
import base64
import json
import shutil
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from temporalio import activity
from temporalio.client import WorkflowFailureError
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from epochvane.api import create_app
from epochvane.attachments import AttachmentStore, AttachmentUpload
from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore
from epochvane.models import ModelProxy
from epochvane.orchestration import (
    AgentRunWorkflow,
    BranchRefused,
    ContinuationError,
    Decision,
    Guidance,
    Phase,
    PublishDenied,
    RunActivities,
    RunStillRunning,
    StopRequest,
    WorkspaceGone,
    build_worker,
    publish_run,
    route_message,
    start_run,
)
from epochvane.orchestration.stopping import STOP_REPLY
from epochvane.resolution import RunResolver, RunSnapshot
from epochvane.resources import AgentRun
from epochvane.runtimes import (
    AgentActivity,
    AgentReply,
    AgentUsage,
    FailureKind,
    RuntimeFailure,
    ScriptedRuntime,
)
from epochvane.sandboxes import ExecResult, LocalSandboxProvider
from epochvane.scm import Git, GitError, Workspace

pytestmark = pytest.mark.asyncio(loop_scope="module")


async def pending_decision(api, path: str) -> str:
    for _ in range(100):
        status = (await api.get(path)).json()
        if status.get("pendingDecision"):
            return status["pendingDecision"]["id"]
        await asyncio.sleep(0.1)
    raise AssertionError("no pending decision")


async def wait_for_phase(api, path: str, phase: str) -> dict:
    for _ in range(100):
        status = (await api.get(path)).json()
        if status["phase"] == phase:
            return status
        await asyncio.sleep(0.1)
    raise AssertionError(f"never reached {phase}")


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


async def rejecting_review(request):
    return AgentReply(text=json.dumps({"approved": False, "summary": "no", "issues": ["x"]}))


async def repeating_review(request):
    return AgentReply(
        text=json.dumps({"approved": False, "summary": "no", "issues": ["x"], "repeats": ["x"]})
    )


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
            attachments=AttachmentStore(tmp_path / "attachments"),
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
    assert status.change.title == "Write a report"
    assert status.change.summary == "Scripted plan"
    assert status.change.changes == ("Write report",)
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


async def test_a_blocked_plan_asks_the_operator_before_starting_tasks(
    env, make_worker, snapshot_for
):
    async def blocked(request):
        return AgentReply(text=json.dumps({"summary": "s", "blocked": "needs a merge"}))

    runtime = Scripted("planner", blocked)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot_for(approvals=UNATTENDED), worker.task_queue)
        pending = await answer(handle, "blocked-1", approved=False)
        assert pending.pending_decision is not None
        assert "needs a merge" in pending.pending_decision.summary
        assert pending.results == ()
        status = await result(handle)

    assert status.phase == Phase.REJECTED
    assert status.results == ()


async def test_guidance_at_a_blocked_plan_gate_replans_with_the_guidance(
    env, make_worker, snapshot_for
):
    async def blocked(request):
        return AgentReply(text=json.dumps({"summary": "s", "blocked": "needs a merge"}))

    runtime = Scripted("planner", blocked)
    snapshot = snapshot_for(approvals={"push": "Denied"})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "blocked-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Plan it as two steps"))
        await answer(handle, "plan-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert len(runtime.requests) == 2
    assert "Plan it as two steps" not in runtime.requests[0].prompt
    assert "Plan it as two steps" in runtime.requests[1].prompt


async def test_review_rejection_triggers_repair(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    async with make_worker(SkepticalRuntime(rejections=1)) as worker:
        status = await (await start_run(env.client, snapshot, worker.task_queue)).result()

    assert status.phase == Phase.COMPLETED
    assert status.repair_round == 1
    assert [r.task_id for r in status.results] == ["task-01", "repair-01"]
    assert status.completed_tasks == status.total_tasks == 1
    assert status.publication is None


async def test_on_request_finishes_without_a_gate_or_a_push(
    env, make_worker, snapshot_for, origin, event_store
):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "OnRequest"})
    async with make_worker() as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert status.publication is None
    assert not kinds(event_store, snapshot, "decision.requested")
    assert branch_files(origin, snapshot.branch) == []
    [closing] = kinds(event_store, snapshot, "closing")
    assert "EPOCHVANE.md" in closing.message
    assert "ask me to push" in closing.message
    assert "{" not in closing.message


async def test_on_request_applies_guidance_arriving_during_review(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "OnRequest"})

    async def during_review(request):
        handle = env.client.get_workflow_handle(snapshot.workflow_id)
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Add a changelog entry"))
        return None

    runtime = Scripted("reviewer", during_review)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "feedback-01"]


async def test_on_request_applies_guidance_arriving_during_finish(
    env, make_worker, snapshot_for, event_store
):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "OnRequest"})

    class GuidingGit(Git):
        def __init__(self) -> None:
            self.signaled = False

        async def commit(self, workspace, message):
            if not self.signaled:
                self.signaled = True
                handle = env.client.get_workflow_handle(snapshot.workflow_id)
                await handle.signal(AgentRunWorkflow.guide, Guidance(text="Add a changelog entry"))
            return await super().commit(workspace, message)

    async with make_worker(git=GuidingGit()) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert status.publication is None
    assert [r.task_id for r in status.results] == ["task-01", "feedback-01"]
    [closing] = kinds(event_store, snapshot, "closing")
    assert "EPOCHVANE.md" in closing.message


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


async def test_a_repeated_review_opens_a_decision_after_one_repair(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    runtime = Scripted("reviewer", rejecting_review, repeating_review)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        pending = await answer(handle, "repeated-1")
        assert pending.pending_decision is not None
        assert "- x" in pending.pending_decision.summary
        assert "more repair rounds" not in pending.pending_decision.summary
        assert [r.task_id for r in pending.results] == ["task-01", "repair-01"]
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert status.review.approved
    assert [r.task_id for r in status.results] == ["task-01", "repair-01"]


async def test_rejecting_a_repeated_review_stops_the_run(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    runtime = Scripted("reviewer", rejecting_review, repeating_review)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "repeated-1", approved=False)
        status = await result(handle)

    assert status.phase == Phase.STOPPED
    assert not status.review.approved


async def test_guidance_on_a_repeated_review_steers_and_completes(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    runtime = Scripted("reviewer", rejecting_review, repeating_review)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "repeated-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Use the helper in util.py"))
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "repair-01", "steer-01"]


async def test_guidance_at_a_repeated_review_then_accepting_the_next_repeats(
    env, make_worker, snapshot_for, origin
):
    snapshot = snapshot_for(approvals={"plan": "NotRequired"})
    runtime = Scripted("reviewer", rejecting_review, repeating_review, repeating_review)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "repeated-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Use the helper in util.py"))
        await answer(handle, "repeated-2")
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "repair-01", "steer-01"]
    assert status.publication.pushed


async def test_guidance_at_a_repeated_review_then_accepting_the_next_repeats_on_request(
    env, make_worker, snapshot_for, origin
):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "OnRequest"})
    runtime = Scripted("reviewer", rejecting_review, repeating_review, repeating_review)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "repeated-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Use the helper in util.py"))
        await answer(handle, "repeated-2")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "repair-01", "steer-01"]
    assert status.publication is None


async def test_guidance_at_the_repairs_gate_is_not_reapplied_at_publish(
    env, make_worker, snapshot_for, origin
):
    snapshot = snapshot_for(approvals={"plan": "NotRequired"}, limits={"max_repair_rounds": 0})
    async with make_worker(SkepticalRuntime(rejections=1)) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "repairs-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="Use the helper in util.py"))
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "steer-01"]
    assert status.publication.pushed


async def test_a_repeated_review_skips_a_takeover_role(env, make_worker, snapshot_for):
    approvals = {"plan": "NotRequired", "push": "Denied"}
    base = snapshot_for(approvals=approvals)
    roles = {**base.roles, "takeover": base.roles["implementer"]}
    snapshot = base.model_copy(update={"roles": roles})
    runtime = Scripted("reviewer", rejecting_review, repeating_review)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "repeated-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert [r.task_id for r in status.results] == ["task-01", "repair-01"]
    assert "takeover" not in [r.task_id for r in status.results]


async def test_repairs_gate_says_approving_runs_more_rounds(env, make_worker, snapshot_for):
    approvals = {"plan": "NotRequired", "push": "Denied"}
    snapshot = snapshot_for(approvals=approvals, limits={"max_repair_rounds": 0})
    async with make_worker(SkepticalRuntime(rejections=5)) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        pending = await answer(handle, "repairs-1", approved=False)
        status = await handle.result()

    assert pending.pending_decision is not None
    assert "Approving runs up to 1 more repair rounds" in pending.pending_decision.summary
    assert status.phase == Phase.FAILED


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


async def test_stop_message_ends_a_running_step(env, make_worker, snapshot_for, event_store):
    runtime = StallingRuntime("planner")
    snapshot = snapshot_for()
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await asyncio.wait_for(runtime.stalled.wait(), 10)
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="stop", interrupt=True))
        status = await handle.result()

    assert status.phase == Phase.STOPPED
    events = event_store.read(snapshot.uid)
    replies = [e for e in events if e.kind == "chat.reply"]
    assert len(replies) == 1
    assert replies[0].message == STOP_REPLY
    assert events.index(replies[0]) < next(
        i for i, e in enumerate(events) if e.kind == "phase" and e.message == "Stopped"
    )


async def test_stop_message_at_a_gate(env, make_worker, snapshot_for):
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot_for(), worker.task_queue)
        await wait_for(handle, "plan-1")
        await handle.signal(AgentRunWorkflow.guide, Guidance(text="cancel this"))
        assert (await handle.result()).phase == Phase.STOPPED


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
    assert status.completed_tasks <= status.total_tasks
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


async def test_agent_usage_is_recorded(env, make_worker, snapshot_for, event_store):
    async def with_usage(request):
        return AgentReply(
            text=json.dumps({"summary": "s", "tasks": [{"title": "A", "instructions": "do a"}]}),
            usage=AgentUsage(input=10, output=5),
        )

    runtime = Scripted("planner", with_usage)
    snapshot = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    [usage] = kinds(event_store, snapshot, "usage")
    assert usage.step == "plan"
    assert usage.role == "planner"
    assert usage.data["model"] == "local-planner"
    assert usage.data["inputTokens"] == 10
    assert usage.data["outputTokens"] == 5
    assert usage.data["cacheReadTokens"] == 0
    assert usage.data["cacheWriteTokens"] == 0


async def test_skip_planning_uses_one_direct_task(env, make_worker, snapshot_for):
    runtime = RecordingRuntime()
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    snapshot = snapshot.model_copy(
        update={"run": snapshot.run.model_copy(update={"skip_planning": True})}
    )
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert "planner" not in runtime.prompts
    assert [r.task_id for r in status.results] == ["task-01"]


async def test_skip_planning_does_not_bypass_required_plan_approval(env, make_worker, snapshot_for):
    runtime = RecordingRuntime()
    snapshot = snapshot_for(approvals={"plan": "Required", "push": "Denied"})
    snapshot = snapshot.model_copy(
        update={"run": snapshot.run.model_copy(update={"skip_planning": True})}
    )
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "plan-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert "planner" in runtime.prompts


async def test_continuing_a_run_builds_on_the_parent_work(
    env, make_worker, snapshot_for, origin, event_store, tmp_path
):
    runtime = RecordingRuntime()
    parent = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        parent_status = await result(await start_run(env.client, parent, worker.task_queue))

    parent_status_base = parent_status.workspace.base

    child_snapshot = snapshot_for(approvals=UNATTENDED)
    child_snapshot = child_snapshot.model_copy(
        update={
            "run": child_snapshot.run.model_copy(
                update={"continues": parent.uid, "objective": "Add a footer"}
            ),
        }
    )
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, child_snapshot, worker.task_queue)
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert "This run continues an earlier one" in runtime.prompts["planner"][-1]
    assert parent.branch in runtime.prompts["planner"][-1]
    assert status.workspace is not None
    assert status.workspace.branch == parent.branch
    assert status.workspace.base == parent_status_base
    assert status.change is not None
    assert status.change.title == "Write a report"
    assert status.change.latest == "Add a footer"
    assert status.change.request == "Write a report"


async def test_a_chained_follow_up_builds_on_the_whole_chain(
    env, make_worker, snapshot_for, origin, event_store, tmp_path
):
    runtime = RecordingRuntime()
    a = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        a_status = await result(await start_run(env.client, a, worker.task_queue))

    b = snapshot_for(approvals=UNATTENDED)
    b = b.model_copy(update={"run": b.run.model_copy(update={"continues": a.uid})})
    async with make_worker(runtime) as worker:
        b_status = await result(await start_run(env.client, b, worker.task_queue))

    c = snapshot_for(approvals=UNATTENDED)
    c = c.model_copy(update={"run": c.run.model_copy(update={"continues": b.uid})})
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, c, worker.task_queue)
        status = await result(handle)

    # each follow-up keeps the same branch and the chain's original base
    assert a_status.workspace.branch == b_status.workspace.branch
    assert b_status.workspace.base == a_status.workspace.base
    assert status.phase == Phase.COMPLETED
    assert status.workspace is not None
    assert status.workspace.branch == a_status.workspace.branch
    assert status.workspace.base == a_status.workspace.base


class WritingRuntime(ScriptedRuntime):
    def __init__(self, line: str) -> None:
        self.line = line

    async def run(self, request, sandbox, shell):
        if request.role == "implementer":
            await request.on_activity(AgentActivity("tool", "write NOTES.md"))
            result = await shell(["sh", "-c", 'printf "%s\\n" "$1" >> NOTES.md', "sh", self.line])
            if not result.ok:
                raise RuntimeFailure(result.stderr)
            return AgentReply(text="wrote NOTES.md")
        return await super().run(request, sandbox, shell)


class PushFailingGit(Git):
    async def push(self, workspace: Workspace) -> None:
        raise GitError("git push failed: connection refused")


async def test_a_follow_up_gives_one_cumulative_diff_and_reuses_the_change_request(
    env, make_worker, snapshot_for, origin, event_store, tmp_path, monkeypatch
):
    from epochvane.resources.project import Repository
    from epochvane.scm import pull_requests

    base = subprocess.run(
        ["git", "-C", origin, "rev-parse", "main"], capture_output=True, text=True, check=True
    ).stdout.strip()

    calls = []

    async def fake_run_process(command, cwd, env=None):
        calls.append(list(command))
        if "list" in command:
            return ExecResult(
                exit_code=0, stdout='[{"url":"https://example.test/pr/7"}]\n', stderr=""
            )
        return ExecResult(exit_code=0, stdout="https://example.test/pr/8\n", stderr="")

    monkeypatch.setattr(pull_requests, "run_process", fake_run_process)

    repo = Repository(provider="GitHub", url=f"file://localhost{origin}", default_branch="main")

    def with_github(snapshot):
        return snapshot.model_copy(
            update={"project": snapshot.project.model_copy(update={"repository": repo})}
        )

    parent = with_github(snapshot_for(approvals={"plan": "NotRequired"}))
    async with make_worker(WritingRuntime("parent work")) as worker:
        handle = await start_run(env.client, parent, worker.task_queue)
        await answer(handle, "publish-1")
        parent_status = await result(handle)

    child_snapshot = with_github(snapshot_for(approvals={"plan": "NotRequired"}))
    child_snapshot = child_snapshot.model_copy(
        update={
            "run": child_snapshot.run.model_copy(update={"continues": parent.uid}),
        }
    )
    async with make_worker(WritingRuntime("follow-up work")) as worker:
        handle = await start_run(env.client, child_snapshot, worker.task_queue)
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert status.publication is not None
    assert status.publication.url == "https://example.test/pr/7"
    # the child runs on the parent's branch, with the parent's original base
    assert status.workspace is not None
    assert status.workspace.branch == parent_status.workspace.branch
    assert status.workspace.base == base

    git_dir = str(tmp_path / "workspaces" / f"{child_snapshot.uid}.git")

    def rev(*args: str) -> str:
        return subprocess.run(
            ["git", "--git-dir", git_dir, *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    # the engine's own diff (the reviewer's diff) is cumulative against the original base
    diff = rev("diff", base, f"refs/heads/{status.workspace.branch}")
    assert "+parent work" in diff and "+follow-up work" in diff

    # the pushed branch carries no internal checkpoint commits, only A's and B's publish commits
    log = rev("log", "--format=%s", f"{base}..refs/heads/{status.workspace.branch}")
    assert len(log.splitlines()) == 2
    for subject in log.splitlines():
        assert not (subject.endswith(" task-01") or subject.endswith(" publish")), (
            f"checkpoint commit leaked into history: {log}"
        )

    # the parent opens one change request; the child reuses it and never opens a second
    create_calls = [call for call in calls if "create" in call]
    assert len(create_calls) == 1


async def test_continuing_a_requested_branch_chain_keeps_publishing_checkpoints(
    env, make_worker, snapshot_for, origin, event_store
):
    def remote_head() -> str:
        return subprocess.run(
            ["git", "-C", origin, "rev-parse", "architect-step-3"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def assert_ancestor(old: str, new: str) -> None:
        subprocess.run(
            ["git", "-C", origin, "merge-base", "--is-ancestor", old, new],
            capture_output=True,
            check=True,
        )

    def assert_follow_up(snapshot, status, previous_head: str) -> str:
        assert status.phase == Phase.COMPLETED
        assert status.publication is not None
        assert status.publication.branch == "architect-step-3"
        new_head = remote_head()
        assert_ancestor(previous_head, new_head)
        checkpoints = kinds(event_store, snapshot, "checkpoint")
        assert checkpoints
        assert_ancestor(checkpoints[-1].data["commit"], new_head)
        return new_head

    parent = snapshot_for(approvals={"plan": "NotRequired"})
    parent = parent.model_copy(
        update={"run": parent.run.model_copy(update={"branch": "architect-step-3"})}
    )
    async with make_worker(WritingRuntime("parent work")) as worker:
        handle = await start_run(env.client, parent, worker.task_queue)
        await answer(handle, "publish-1")
        parent_status = await result(handle)
    assert parent_status.publication is not None
    assert parent_status.publication.branch == "architect-step-3"
    previous_head = remote_head()

    child = snapshot_for(approvals={"plan": "NotRequired"})
    child = child.model_copy(update={"run": child.run.model_copy(update={"continues": parent.uid})})
    async with make_worker(WritingRuntime("child work")) as worker:
        handle = await start_run(env.client, child, worker.task_queue)
        await answer(handle, "publish-1")
        child_status = await result(handle)
    previous_head = assert_follow_up(child, child_status, previous_head)

    grandchild = snapshot_for(approvals={"plan": "NotRequired"})
    grandchild = grandchild.model_copy(
        update={"run": grandchild.run.model_copy(update={"continues": child.uid})}
    )
    async with make_worker(WritingRuntime("grandchild work")) as worker:
        handle = await start_run(env.client, grandchild, worker.task_queue)
        await answer(handle, "publish-1")
        grandchild_status = await result(handle)
    assert_follow_up(grandchild, grandchild_status, previous_head)


async def test_requested_branch_is_checked_and_used(env, make_worker, snapshot_for, origin):
    snapshot = snapshot_for(approvals={"plan": "NotRequired"})
    snapshot = snapshot.model_copy(
        update={"run": snapshot.run.model_copy(update={"branch": "architect-step-4"})}
    )
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert status.publication is not None
    assert status.publication.branch == "architect-step-4"
    assert "EPOCHVANE.md" in branch_files(origin, "architect-step-4")


async def test_taken_branch_is_refused_before_run_starts(
    env, make_worker, snapshot_for, origin, tmp_path
):
    name = "architect-step-4"
    git = Git()
    stranger = await git.clone(str(origin), "main", name, tmp_path / "stranger")
    Path(stranger.path, "stranger.txt").write_text("someone else\n")
    await git.commit(stranger, "Stranger work")
    await git.push(stranger)
    before = subprocess.run(
        ["git", "-C", origin, "rev-parse", name], capture_output=True, text=True, check=True
    ).stdout.strip()

    snapshot = snapshot_for(approvals={"plan": "NotRequired"})
    snapshot = snapshot.model_copy(update={"run": snapshot.run.model_copy(update={"branch": name})})
    async with make_worker() as worker:
        with pytest.raises(BranchRefused):
            await start_run(env.client, snapshot, worker.task_queue)

    after = subprocess.run(
        ["git", "-C", origin, "rev-parse", name], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert after == before


async def test_a_follow_up_without_an_open_change_request_opens_one(
    env, make_worker, snapshot_for, origin, tmp_path, monkeypatch
):
    from epochvane.resources.project import Repository
    from epochvane.scm import pull_requests

    async def fake_run_process(command, cwd, env=None):
        if "list" in command:
            return ExecResult(exit_code=0, stdout="[]\n", stderr="")
        return ExecResult(exit_code=0, stdout="https://example.test/pr/8\n", stderr="")

    monkeypatch.setattr(pull_requests, "run_process", fake_run_process)

    repo = Repository(provider="GitHub", url=f"file://localhost{origin}", default_branch="main")

    def with_github(snapshot):
        return snapshot.model_copy(
            update={"project": snapshot.project.model_copy(update={"repository": repo})}
        )

    parent = with_github(snapshot_for(approvals={"plan": "NotRequired"}))
    async with make_worker(WritingRuntime("parent work")) as worker:
        handle = await start_run(env.client, parent, worker.task_queue)
        await answer(handle, "publish-1")
        await result(handle)

    child_snapshot = with_github(snapshot_for(approvals={"plan": "NotRequired"}))
    child_snapshot = child_snapshot.model_copy(
        update={
            "run": child_snapshot.run.model_copy(update={"continues": parent.uid}),
        }
    )
    async with make_worker(WritingRuntime("follow-up work")) as worker:
        handle = await start_run(env.client, child_snapshot, worker.task_queue)
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert status.publication is not None
    assert status.publication.url == "https://example.test/pr/8"


async def test_a_planner_title_names_the_opened_change_request(
    env, make_worker, snapshot_for, origin, monkeypatch
):
    from epochvane.resources.project import Repository
    from epochvane.scm import pull_requests

    class TitledRuntime(ScriptedRuntime):
        async def run(self, request, sandbox, shell):
            if request.role == "planner":
                return AgentReply(
                    text=json.dumps(
                        {
                            "title": "Write the report",
                            "summary": "Scripted plan",
                            "tasks": [
                                {"title": "Write report", "instructions": request.prompt[:200]}
                            ],
                        }
                    )
                )
            return await super().run(request, sandbox, shell)

    calls = []

    async def fake_run_process(command, cwd, env=None):
        calls.append(list(command))
        if "list" in command:
            return ExecResult(exit_code=0, stdout="[]\n", stderr="")
        return ExecResult(exit_code=0, stdout="https://example.test/pr/9\n", stderr="")

    monkeypatch.setattr(pull_requests, "run_process", fake_run_process)

    repo = Repository(provider="GitHub", url=f"file://localhost{origin}", default_branch="main")
    snapshot = snapshot_for(approvals={"plan": "NotRequired"})
    snapshot = snapshot.model_copy(
        update={"project": snapshot.project.model_copy(update={"repository": repo})}
    )
    async with make_worker(TitledRuntime()) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    [create] = [call for call in calls if "create" in call]
    assert create[create.index("--title") + 1] == "Write the report"
    body = create[create.index("--body") + 1]
    assert "Scripted plan" in body
    assert "- Write report" in body


async def test_a_failed_workspace_setup_fails_the_run_with_the_reason(
    env, make_worker, snapshot_for, origin, event_store, tmp_path
):
    parent = snapshot_for(approvals=UNATTENDED)
    async with make_worker() as worker:
        await result(await start_run(env.client, parent, worker.task_queue))

    child_snapshot = snapshot_for(approvals=UNATTENDED)
    child_snapshot = child_snapshot.model_copy(
        update={"run": child_snapshot.run.model_copy(update={"continues": parent.uid})}
    )

    # the published branch gains a commit the parent run did not make
    subprocess.run(
        ["git", "clone", str(origin), str(tmp_path / "stranger")],
        check=True,
        capture_output=True,
    )
    (tmp_path / "stranger" / "new.txt").write_text("one\n")
    subprocess.run(
        ["git", "-C", str(tmp_path / "stranger"), "checkout", "-B", parent.branch],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path / "stranger"),
            "-c",
            "user.name=x",
            "-c",
            "user.email=x@localhost",
            "commit",
            "--allow-empty",
            "--message",
            "someone else's commit",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path / "stranger"),
            "push",
            "--force",
            "origin",
            parent.branch,
        ],
        check=True,
        capture_output=True,
    )

    async with make_worker() as worker:
        handle = await start_run(env.client, child_snapshot, worker.task_queue)
        status = await result(handle)

    assert status.phase == Phase.FAILED
    assert status.failure is not None
    assert status.failure.step == "continue_workspace"
    assert "refuse to build on it" in status.failure.message
    phases = [e.message for e in kinds(event_store, child_snapshot, "phase")]
    assert phases[-1] == "Failed"
    [failed] = kinds(event_store, child_snapshot, "agent.failed")
    assert failed.step == "continue_workspace"
    assert "refuse to build on it" in failed.message
    assert failed.data["failure"]["step"] == "continue_workspace"


async def test_a_failed_push_fails_the_publish_step_and_stays_continuable(
    env, make_worker, snapshot_for, origin, event_store, tmp_path
):
    child = snapshot_for(approvals={"plan": "NotRequired"})
    async with make_worker(git=PushFailingGit()) as worker:
        handle = await start_run(env.client, child, worker.task_queue)
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.FAILED
    assert status.failure is not None
    assert status.failure.step == "publish"
    assert "git push failed" in status.failure.message

    # the work is still reachable through the workspace's checkpoint, so a follow-up can build on it
    follow_up = snapshot_for(approvals=UNATTENDED)
    follow_up = follow_up.model_copy(
        update={"run": follow_up.run.model_copy(update={"continues": child.uid})}
    )
    async with make_worker() as worker:
        status = await result(await start_run(env.client, follow_up, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert status.workspace is not None
    assert status.workspace.branch == child.branch
    assert status.workspace.base, "the follow-up must start from the parent's base commit"


async def test_a_continuing_run_whose_push_fails_stays_continuable(
    env, make_worker, snapshot_for, event_store, tmp_path
):
    def continuing(snapshot, parent):
        run = snapshot.run.model_copy(update={"continues": parent.uid})
        return snapshot.model_copy(update={"run": run})

    parent = snapshot_for(approvals=UNATTENDED)
    async with make_worker(WritingRuntime("parent work")) as worker:
        await result(await start_run(env.client, parent, worker.task_queue))

    child = continuing(snapshot_for(approvals={"plan": "NotRequired"}), parent)
    async with make_worker(WritingRuntime("child work"), git=PushFailingGit()) as worker:
        handle = await start_run(env.client, child, worker.task_queue)
        await answer(handle, "publish-1")
        failed = await result(handle)

    assert failed.phase == Phase.FAILED
    assert failed.failure is not None
    assert failed.failure.step == "publish"
    assert "git push failed" in failed.failure.message
    failures = kinds(event_store, child, "agent.failed")
    assert all(event.step != "continue_workspace" for event in failures)

    follow_up = continuing(snapshot_for(approvals=UNATTENDED), child)
    async with make_worker(WritingRuntime("follow-up work")) as worker:
        status = await result(await start_run(env.client, follow_up, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert status.workspace is not None
    assert status.workspace.branch == parent.branch
    assert status.workspace.base == failed.workspace.base
    notes = (tmp_path / "workspaces" / follow_up.uid / "NOTES.md").read_text()
    assert notes.splitlines() == ["parent work", "child work", "follow-up work"]


async def test_a_failed_workspace_setup_still_leaves_the_run_continuable(
    env, make_worker, snapshot_for, origin, event_store, tmp_path
):
    parent = snapshot_for(approvals=UNATTENDED)
    async with make_worker() as worker:
        await result(await start_run(env.client, parent, worker.task_queue))

    child_snapshot = snapshot_for(approvals=UNATTENDED)
    child_snapshot = child_snapshot.model_copy(
        update={"run": child_snapshot.run.model_copy(update={"continues": parent.uid})}
    )

    subprocess.run(
        ["git", "clone", str(origin), str(tmp_path / "stranger")],
        check=True,
        capture_output=True,
    )
    # reset to the base branch so the stranger's commit diverges from the parent's head
    subprocess.run(
        ["git", "-C", str(tmp_path / "stranger"), "checkout", "main"],
        check=True,
        capture_output=True,
    )
    (tmp_path / "stranger" / "new.txt").write_text("one\n")
    subprocess.run(
        ["git", "-C", str(tmp_path / "stranger"), "add", "new.txt"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path / "stranger"),
            "checkout",
            "-B",
            parent.branch,
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path / "stranger"),
            "-c",
            "user.name=x",
            "-c",
            "user.email=x@localhost",
            "commit",
            "--allow-empty",
            "--message",
            "someone else's divergent commit",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path / "stranger"),
            "push",
            "--force",
            "origin",
            parent.branch,
        ],
        check=True,
        capture_output=True,
    )

    async with make_worker() as worker:
        handle = await start_run(env.client, child_snapshot, worker.task_queue)
        status = await result(handle)

    assert status.phase == Phase.FAILED
    assert status.failure is not None
    assert status.failure.step == "continue_workspace"

    # the failed child never continued the parent, so the parent is still continuable from
    # its local workspace once the divergent remote branch is removed
    subprocess.run(
        ["git", "-C", str(tmp_path / "stranger"), "push", "origin", f":{parent.branch}"],
        check=True,
        capture_output=True,
    )
    follow_up = snapshot_for(approvals=UNATTENDED)
    follow_up = follow_up.model_copy(
        update={"run": follow_up.run.model_copy(update={"continues": parent.uid})}
    )
    async with make_worker() as worker:
        status = await result(await start_run(env.client, follow_up, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert status.workspace is not None
    assert status.workspace.branch == parent.branch


async def test_continuing_a_run_from_another_project_is_refused(
    env, config_dir, snapshot_for, tmp_path
):

    queue = f"test-{uuid.uuid4()}"
    events = JsonlEventStore(tmp_path / "events")
    activities = RunActivities(
        runtimes={"scripted": ScriptedRuntime()},
        sandboxes=LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=events,
        gateway=ModelProxy(EnvSecretResolver({}), "http://proxy"),
    )
    app = create_app(env.client, YamlConfigurationProvider(config_dir), events, task_queue=queue)
    async with build_worker(env.client, activities, task_queue=queue):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
            parent = (
                await client.post("/runs", json={"project": "platform-ops", "objective": "Do it"})
            ).json()
            path = f"/runs/{parent['namespace']}/{parent['uid']}"
            assert await pending_decision(client, path) == "plan-1"
            assert (await client.post(f"{path}/stop")).status_code == 202
            await wait_for_phase(client, path, "Stopped")

    child = snapshot_for(approvals={"plan": "NotRequired"})
    child = child.model_copy(
        update={
            "project_name": "other-project",
            "run": child.run.model_copy(update={"continues": parent["uid"]}),
        }
    )
    with pytest.raises(ContinuationError, match="belongs to project"):
        await start_run(env.client, child)


async def test_publish_run_pushes_a_finished_on_request_run(env, make_worker, snapshot_for, origin):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "OnRequest"})
    async with make_worker() as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))
        assert status.phase == Phase.COMPLETED
        publication = await publish_run(
            env.client, snapshot.namespace, snapshot.uid, False, worker.task_queue
        )

    assert publication.pushed
    assert "EPOCHVANE.md" in branch_files(origin, snapshot.branch)


async def test_publish_run_opens_a_change_request_with_the_run_change(
    env, make_worker, snapshot_for, origin, monkeypatch
):
    from epochvane.resources.project import Repository
    from epochvane.scm import pull_requests

    calls = []

    async def fake_run_process(command, cwd, env=None):
        calls.append(list(command))
        if "list" in command:
            return ExecResult(exit_code=0, stdout="[]\n", stderr="")
        return ExecResult(exit_code=0, stdout="https://example.test/pr/8\n", stderr="")

    monkeypatch.setattr(pull_requests, "run_process", fake_run_process)

    repo = Repository(provider="GitHub", url=f"file://localhost{origin}", default_branch="main")
    snapshot = snapshot_for(
        approvals={"plan": "NotRequired", "push": "OnRequest", "pull_request": "OnRequest"}
    )
    snapshot = snapshot.model_copy(
        update={"project": snapshot.project.model_copy(update={"repository": repo})}
    )
    async with make_worker() as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))
        assert status.phase == Phase.COMPLETED
        publication = await publish_run(
            env.client, snapshot.namespace, snapshot.uid, True, worker.task_queue
        )

    assert publication.pushed
    assert publication.url == "https://example.test/pr/8"
    [create] = [call for call in calls if "create" in call]
    assert "Scripted plan" in create[create.index("--body") + 1]


async def test_publish_run_refuses_a_push_denied_run(env, make_worker, snapshot_for):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    async with make_worker() as worker:
        await result(await start_run(env.client, snapshot, worker.task_queue))
        with pytest.raises(PublishDenied, match=snapshot.uid):
            await publish_run(
                env.client, snapshot.namespace, snapshot.uid, False, worker.task_queue
            )


async def test_publish_run_refuses_a_run_waiting_at_the_plan_gate(env, make_worker, snapshot_for):
    snapshot = snapshot_for()
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await wait_for(handle, "plan-1")
        with pytest.raises(RunStillRunning, match=snapshot.uid):
            await publish_run(
                env.client, snapshot.namespace, snapshot.uid, False, worker.task_queue
            )
        await handle.terminate()


async def test_publish_run_refuses_a_finished_run_whose_workspace_is_gone(
    env, make_worker, snapshot_for, tmp_path
):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "OnRequest"})
    async with make_worker() as worker:
        await result(await start_run(env.client, snapshot, worker.task_queue))
        for child in (tmp_path / "workspaces").iterdir():
            shutil.rmtree(child)
        with pytest.raises(WorkspaceGone, match=snapshot.uid):
            await publish_run(
                env.client, snapshot.namespace, snapshot.uid, False, worker.task_queue
            )


def _git(cwd, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _advance_main(tmp_path, origin, name: str, filename: str, content: str) -> str:
    clone = tmp_path / name
    _git(tmp_path, "clone", "--quiet", str(origin), str(clone))
    (clone / filename).write_text(content)
    _git(clone, "add", filename)
    _git(
        clone,
        "-c",
        "user.name=main",
        "-c",
        "user.email=main@localhost",
        "commit",
        "--quiet",
        "-m",
        "main work",
    )
    _git(clone, "push", "--quiet", "origin", "main")
    return _git(origin, "rev-parse", "main")


async def _published_parent(env, make_worker, snapshot_for):
    parent = snapshot_for(approvals={"plan": "NotRequired"})
    async with make_worker(WritingRuntime("parent work")) as worker:
        handle = await start_run(env.client, parent, worker.task_queue)
        await answer(handle, "publish-1")
        status = await result(handle)
    assert status.phase == Phase.COMPLETED
    return parent, status


def _update_child(snapshot_for, parent_uid, approvals=None, limits=None):
    snapshot = snapshot_for(approvals=approvals or {"plan": "NotRequired"}, limits=limits or {})
    return snapshot.model_copy(
        update={
            "run": snapshot.run.model_copy(
                update={"continues": parent_uid, "update_from_base": True}
            )
        }
    )


class ResolvingRuntime(ScriptedRuntime):
    def __init__(self) -> None:
        self.prompts: dict[str, list[str]] = {}

    async def run(self, request, sandbox, shell):
        self.prompts.setdefault(request.role, []).append(request.prompt)
        if request.role == "implementer" and "conflict" in request.prompt.lower():
            result = await shell(
                ["sh", "-c", "printf 'parent work\\nmain work\\n' > NOTES.md", "sh"]
            )
            if not result.ok:
                raise RuntimeFailure(result.stderr)
            return AgentReply(text="resolved NOTES.md")
        return await super().run(request, sandbox, shell)


async def test_update_from_base_resolves_conflicts_with_a_two_parent_merge(
    env, make_worker, snapshot_for, origin, tmp_path
):
    parent, _ = await _published_parent(env, make_worker, snapshot_for)
    branch = parent.branch
    pushed_head = _git(origin, "rev-parse", branch)
    main_head = _advance_main(tmp_path, origin, "main-clone", "NOTES.md", "main work\n")

    runtime = ResolvingRuntime()
    child = _update_child(snapshot_for, parent.uid)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, child, worker.task_queue)
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    head = _git(origin, "rev-parse", branch)
    assert _git(origin, "rev-parse", f"{head}^1") == pushed_head
    assert _git(origin, "rev-parse", f"{head}^2") == main_head
    notes = _git(origin, "show", f"{branch}:NOTES.md")
    assert set(notes.splitlines()) == {"parent work", "main work"}
    assert "<<<<<<<" not in notes and ">>>>>>>" not in notes
    subprocess.run(
        ["git", "-C", str(origin), "merge-base", "--is-ancestor", "main", branch],
        check=True,
        capture_output=True,
    )
    assert status.completed_tasks == status.total_tasks == 1
    assert "both parents" in runtime.prompts["reviewer"][-1]


async def test_update_from_base_clean_merge_needs_no_agent_step(
    env, make_worker, snapshot_for, origin, tmp_path
):
    parent, _ = await _published_parent(env, make_worker, snapshot_for)
    main_head = _advance_main(tmp_path, origin, "main-clone", "other.txt", "from main\n")

    runtime = RecordingRuntime()
    child = _update_child(snapshot_for, parent.uid)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, child, worker.task_queue)
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert runtime.prompts == {}
    assert status.results == ()
    head = _git(origin, "rev-parse", parent.branch)
    assert _git(origin, "rev-parse", f"{head}^1")
    assert _git(origin, "rev-parse", f"{head}^2") == main_head
    assert status.workspace is not None
    assert status.workspace.base == main_head


async def test_update_from_base_clean_merge_on_request_does_not_push_until_requested(
    env, make_worker, snapshot_for, origin, tmp_path
):
    parent, _ = await _published_parent(env, make_worker, snapshot_for)
    _advance_main(tmp_path, origin, "main-clone", "other.txt", "from main\n")

    child = _update_child(
        snapshot_for, parent.uid, approvals={"plan": "NotRequired", "push": "OnRequest"}
    )
    async with make_worker() as worker:
        status = await result(await start_run(env.client, child, worker.task_queue))
        assert status.phase == Phase.COMPLETED
        assert status.publication is None
        publication = await publish_run(
            env.client, child.namespace, child.uid, False, worker.task_queue
        )

    assert publication.pushed
    head = _git(origin, "rev-parse", parent.branch)
    assert _git(origin, "rev-parse", f"{head}^2")


async def test_update_from_base_leftover_markers_open_the_conflicts_gate(
    env, make_worker, snapshot_for, origin, tmp_path
):
    parent, _ = await _published_parent(env, make_worker, snapshot_for)
    _advance_main(tmp_path, origin, "main-clone", "NOTES.md", "main work\n")

    child = _update_child(snapshot_for, parent.uid, limits={"max_repair_rounds": 0})
    async with make_worker() as worker:
        handle = await start_run(env.client, child, worker.task_queue)
        pending = await answer(handle, "conflicts-1", approved=False)
        assert pending.pending_decision is not None
        assert "NOTES.md" in pending.pending_decision.summary
        status = await result(handle)

    assert status.phase == Phase.FAILED


async def test_a_follow_up_of_a_clean_update_has_the_merged_base(
    env, make_worker, snapshot_for, origin, tmp_path
):
    parent, _ = await _published_parent(env, make_worker, snapshot_for)
    main_head = _advance_main(tmp_path, origin, "main-clone", "other.txt", "from main\n")

    child = _update_child(snapshot_for, parent.uid)
    async with make_worker() as worker:
        handle = await start_run(env.client, child, worker.task_queue)
        await answer(handle, "publish-1")
        assert (await result(handle)).phase == Phase.COMPLETED

    grandchild = _update_child(
        snapshot_for, child.uid, approvals={"plan": "NotRequired", "push": "Denied"}
    )
    async with make_worker() as worker:
        status = await result(await start_run(env.client, grandchild, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert status.workspace is not None
    assert status.workspace.base == main_head


ATTACHMENT_PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"


def _save_attachment(tmp_path, snapshot):
    return AttachmentStore(tmp_path / "attachments").save(
        snapshot.uid,
        [
            AttachmentUpload(
                name="page.png",
                mime_type="image/png",
                data=base64.b64encode(ATTACHMENT_PNG).decode(),
            )
        ],
    )


def _attachment_path(tmp_path, snapshot, saved):
    return str(AttachmentStore(tmp_path / "attachments").directory(snapshot.uid) / saved[0].file)


def _with_role_vision(snapshot, role_name, vision):
    roles = dict(snapshot.roles)
    role = roles[role_name]
    roles[role_name] = role.model_copy(
        update={
            "model": role.model.model_copy(update={"vision": vision}),
            "alternates": tuple(
                alternate.model_copy(
                    update={"model": alternate.model.model_copy(update={"vision": vision})}
                )
                for alternate in role.alternates
            ),
        }
    )
    return snapshot.model_copy(update={"roles": roles})


def _skip_planning_snapshot(snapshot_for, tmp_path):
    snapshot = snapshot_for(approvals={"plan": "NotRequired", "push": "Denied"})
    snapshot = snapshot.model_copy(
        update={"run": snapshot.run.model_copy(update={"skip_planning": True})}
    )
    return snapshot.model_copy(update={"attachments": _save_attachment(tmp_path, snapshot)})


class ImagePlannerRuntime(RecordingRuntime):
    def __init__(self, path: str) -> None:
        super().__init__()
        self.path = path
        self.read_ok = False

    async def run(self, request, sandbox, shell):
        if request.role == "planner":
            self.prompts.setdefault(request.role, []).append(request.prompt)
            result = await shell(["sh", "-c", 'test -s "$1"', "sh", self.path])
            self.read_ok = result.ok
            return AgentReply(
                text=json.dumps(
                    {
                        "summary": "Build the button",
                        "tasks": [
                            {
                                "title": "Build the button",
                                "instructions": ("A red button, 320 by 48 pixels, labelled Save"),
                                "test": "true",
                            }
                        ],
                    }
                )
            )
        return await super().run(request, sandbox, shell)


async def test_planner_reads_image_and_writes_what_it_shows_into_the_task(
    env, make_worker, snapshot_for, tmp_path
):
    snapshot = snapshot_for(approvals=UNATTENDED)
    saved = _save_attachment(tmp_path, snapshot)
    snapshot = snapshot.model_copy(update={"attachments": saved})
    runtime = ImagePlannerRuntime(_attachment_path(tmp_path, snapshot, saved))
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert runtime.read_ok
    assert runtime.path in runtime.prompts["planner"][0]
    assert "A red button, 320 by 48 pixels, labelled Save" in runtime.prompts["implementer"][0]
    assert runtime.path not in runtime.prompts["implementer"][0]


async def test_steering_with_an_image_reaches_the_restarted_step(
    env, make_worker, snapshot_for, tmp_path
):
    runtime = StallingRuntime("implementer")
    snapshot = snapshot_for(approvals=UNATTENDED)
    saved = _save_attachment(tmp_path, snapshot)
    path = _attachment_path(tmp_path, snapshot, saved)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await asyncio.wait_for(runtime.stalled.wait(), 10)
        await handle.signal(
            AgentRunWorkflow.guide,
            Guidance(text="Match this", interrupt=True, attachments=saved),
        )
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    first, restarted = runtime.prompts["implementer"][:2]
    assert "Match this" not in first
    assert "Match this" in restarted
    assert path in restarted


async def test_skip_planning_still_plans_when_a_builder_cannot_see_images(
    env, make_worker, snapshot_for, tmp_path
):
    for vision, planner_runs in ((False, True), (True, False)):
        runtime = RecordingRuntime()
        snapshot = _with_role_vision(
            _skip_planning_snapshot(snapshot_for, tmp_path), "implementer", vision
        )
        async with make_worker(runtime) as worker:
            status = await result(await start_run(env.client, snapshot, worker.task_queue))

        assert status.phase == Phase.COMPLETED
        assert ("planner" in runtime.prompts) is planner_runs


async def test_skip_planning_still_plans_when_a_permitted_model_cannot_see_images(
    env, make_worker, snapshot_for, tmp_path
):
    snapshot = _with_role_vision(
        _skip_planning_snapshot(snapshot_for, tmp_path), "implementer", True
    )
    role = snapshot.roles["implementer"]
    assert role.alternates
    roles = dict(snapshot.roles)
    roles["implementer"] = role.model_copy(
        update={
            "alternates": (
                role.alternates[0].model_copy(
                    update={"model": role.alternates[0].model.model_copy(update={"vision": False})}
                ),
                *role.alternates[1:],
            )
        }
    )
    snapshot = snapshot.model_copy(update={"roles": roles})
    runtime = RecordingRuntime()
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert "planner" in runtime.prompts


async def test_skip_planning_still_plans_when_the_takeover_role_cannot_see_images(
    env, make_worker, snapshot_for, tmp_path
):
    snapshot = _with_role_vision(
        _skip_planning_snapshot(snapshot_for, tmp_path), "implementer", True
    )
    roles = dict(snapshot.roles)
    roles["takeover"] = roles["implementer"].model_copy(
        update={
            "model": roles["implementer"].model.model_copy(update={"vision": False}),
            "alternates": tuple(
                alternate.model_copy(
                    update={"model": alternate.model.model_copy(update={"vision": False})}
                )
                for alternate in roles["implementer"].alternates
            ),
        }
    )
    snapshot = snapshot.model_copy(update={"roles": roles})
    runtime = RecordingRuntime()
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, snapshot, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert "planner" in runtime.prompts


async def test_skip_planning_continuing_run_plans_when_only_the_parent_had_images(
    env, make_worker, snapshot_for, tmp_path
):
    runtime = RecordingRuntime()
    parent = snapshot_for(approvals=UNATTENDED)
    saved = _save_attachment(tmp_path, parent)
    parent = parent.model_copy(update={"attachments": saved})
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, parent, worker.task_queue))
    assert status.phase == Phase.COMPLETED

    child = snapshot_for(approvals=UNATTENDED)
    for role_name in ("implementer", "takeover"):
        if role_name in child.roles:
            child = _with_role_vision(child, role_name, False)
    child = child.model_copy(
        update={
            "run": child.run.model_copy(update={"skip_planning": True, "continues": parent.uid})
        }
    )
    assert child.attachments == ()
    runtime.prompts.clear()
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, child, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert "planner" in runtime.prompts
    assert _attachment_path(tmp_path, child, saved) in runtime.prompts["planner"][-1]


def _blind_skip_planning_child(snapshot_for, parent):
    child = snapshot_for(approvals=UNATTENDED)
    for role_name in ("implementer", "takeover"):
        if role_name in child.roles:
            child = _with_role_vision(child, role_name, False)
    return child.model_copy(
        update={
            "run": child.run.model_copy(update={"skip_planning": True, "continues": parent.uid})
        }
    )


class RouteRuntime(RecordingRuntime):
    async def run(self, request, sandbox, shell):
        if request.role == "planner" and request.prompt.startswith(
            "You are the architect in a chat about finished work."
        ):
            return AgentReply(text=json.dumps({"kind": "answer", "reply": "It wrote the report."}))
        return await super().run(request, sandbox, shell)


async def test_skip_planning_continuing_run_plans_when_the_parent_was_guided_with_an_image(
    env, make_worker, snapshot_for, tmp_path
):
    runtime = StallingRuntime("implementer")
    parent = snapshot_for(approvals=UNATTENDED)
    saved = _save_attachment(tmp_path, parent)
    async with make_worker(runtime) as worker:
        handle = await start_run(env.client, parent, worker.task_queue)
        await asyncio.wait_for(runtime.stalled.wait(), 10)
        await handle.signal(
            AgentRunWorkflow.guide,
            Guidance(text="Match this", interrupt=True, attachments=saved),
        )
        assert (await result(handle)).phase == Phase.COMPLETED

    child = _blind_skip_planning_child(snapshot_for, parent)
    assert child.attachments == ()
    runtime.prompts.clear()
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, child, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert "planner" in runtime.prompts
    assert _attachment_path(tmp_path, child, saved) in runtime.prompts["planner"][-1]


async def test_skip_planning_continuing_run_plans_when_the_parent_was_routed_an_image(
    env, make_worker, snapshot_for, tmp_path
):
    runtime = RouteRuntime()
    parent = snapshot_for(approvals=UNATTENDED)
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, parent, worker.task_queue))
    assert status.phase == Phase.COMPLETED

    saved = _save_attachment(tmp_path, parent)
    async with make_worker(runtime) as worker:
        route = await route_message(
            env.client,
            parent.namespace,
            parent.uid,
            "What did you do?",
            attachments=saved,
            task_queue=worker.task_queue,
        )
    assert route.kind == "answer"

    child = _blind_skip_planning_child(snapshot_for, parent)
    assert child.attachments == ()
    runtime.prompts.clear()
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, child, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert "planner" in runtime.prompts
    assert _attachment_path(tmp_path, child, saved) in runtime.prompts["planner"][-1]


async def test_skip_planning_grandchild_plans_when_the_grandparent_had_images(
    env, make_worker, snapshot_for, tmp_path
):
    runtime = RecordingRuntime()
    grandparent = snapshot_for(approvals=UNATTENDED)
    saved = _save_attachment(tmp_path, grandparent)
    grandparent = grandparent.model_copy(update={"attachments": saved})
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, grandparent, worker.task_queue))
    assert status.phase == Phase.COMPLETED

    child = snapshot_for(approvals=UNATTENDED)
    child = child.model_copy(
        update={"run": child.run.model_copy(update={"continues": grandparent.uid})}
    )
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, child, worker.task_queue))
    assert status.phase == Phase.COMPLETED

    grandchild = _blind_skip_planning_child(snapshot_for, child)
    assert grandchild.attachments == ()
    runtime.prompts.clear()
    async with make_worker(runtime) as worker:
        status = await result(await start_run(env.client, grandchild, worker.task_queue))

    assert status.phase == Phase.COMPLETED
    assert "planner" in runtime.prompts
    assert _attachment_path(tmp_path, grandchild, saved) in runtime.prompts["planner"][-1]


async def test_published_run_never_publishes_or_records_an_attachment(
    env, make_worker, snapshot_for, origin, event_store, tmp_path
):
    snapshot = snapshot_for()
    saved = _save_attachment(tmp_path, snapshot)
    snapshot = snapshot.model_copy(update={"attachments": saved})
    async with make_worker() as worker:
        handle = await start_run(env.client, snapshot, worker.task_queue)
        await answer(handle, "plan-1")
        await answer(handle, "publish-1")
        status = await result(handle)

    assert status.phase == Phase.COMPLETED
    assert status.publication is not None and status.publication.pushed
    pushed = branch_files(origin, snapshot.branch)
    assert saved[0].file not in pushed
    assert not any(name.startswith("image-") for name in pushed)
    assert status.workspace is not None
    assert not list(Path(status.workspace.path).rglob(saved[0].file))
    history = subprocess.run(
        ["git", "-C", str(origin), "log", "--all", "-p"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    encoded = base64.b64encode(ATTACHMENT_PNG).decode()
    assert encoded not in history
    events = "".join(event.model_dump_json() for event in event_store.read(snapshot.uid))
    assert encoded not in events
    [request] = kinds(event_store, snapshot, "request")
    assert request.data["attachments"] == [
        {"name": "page.png", "mimeType": "image/png", "size": len(ATTACHMENT_PNG)}
    ]
    assert all(set(entry) == {"name", "mimeType", "size"} for entry in request.data["attachments"])

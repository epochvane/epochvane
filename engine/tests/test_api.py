import asyncio
import shutil
import uuid
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from epochvane.api import create_app
from epochvane.api.app import _sse
from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore, RunEvent
from epochvane.models import ModelProxy
from epochvane.orchestration import RunActivities, build_worker
from epochvane.runtimes import ScriptedRuntime
from epochvane.sandboxes import LocalSandboxProvider

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def env():
    async with await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter,
        dev_server_existing_path=shutil.which("temporal"),
    ) as environment:
        yield environment


@pytest_asyncio.fixture(loop_scope="module")
async def api(env, config_dir, tmp_path):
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
            yield client


async def pending_decision(api, path: str) -> str:
    for _ in range(100):
        status = (await api.get(path)).json()
        if status.get("pendingDecision"):
            return status["pendingDecision"]["id"]
        await asyncio.sleep(0.1)
    raise AssertionError("no pending decision")


async def test_lists_projects(api):
    assert (await api.get("/projects")).json() == ["platform-ops"]


async def test_create_decide_and_list_run(api):
    created = await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})
    assert created.status_code == 201
    run = created.json()
    path = f"/runs/{run['namespace']}/{run['uid']}"

    decision = await pending_decision(api, path)
    assert decision == "plan-1"
    reply = await api.post(f"{path}/decisions/{decision}", json={"approved": False})
    assert reply.status_code == 202

    for _ in range(100):
        if (await api.get(path)).json()["phase"] == "Rejected":
            break
        await asyncio.sleep(0.1)
    listed = {r["uid"]: r for r in (await api.get("/runs")).json()}
    assert listed[run["uid"]]["name"] == run["name"]
    assert listed[run["uid"]]["project"] == "platform-ops"


async def test_unknown_project_is_unprocessable(api):
    response = await api.post("/runs", json={"project": "absent", "objective": "x"})
    assert response.status_code == 422


async def test_missing_run_is_not_found(api):
    assert (await api.get("/runs/epochvane/absent")).status_code == 404


async def test_sse_frames_events():
    async def source():
        yield RunEvent(run="r", at=datetime.now(UTC), kind="phase", message="Planning", seq=3)

    frames = [frame async for frame in _sse(source())]
    assert frames[0].startswith("id: 3\nevent: phase\ndata: {")

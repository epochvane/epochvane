import asyncio
import base64
import shutil
import uuid
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from temporalio.client import WorkflowFailureError
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from epochvane.api import create_app
from epochvane.api.app import _sse
from epochvane.attachments import AttachmentStore
from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore, RunEvent
from epochvane.models import ModelProxy
from epochvane.orchestration import RunActivities, build_worker
from epochvane.runtimes import ScriptedRuntime
from epochvane.sandboxes import LocalSandboxProvider
from epochvane.scm import Git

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
    store = AttachmentStore(tmp_path / "attachments")
    activities = RunActivities(
        runtimes={"scripted": ScriptedRuntime()},
        sandboxes=LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=events,
        gateway=ModelProxy(EnvSecretResolver({}), "http://proxy"),
        attachments=store,
    )
    app = create_app(
        env.client,
        YamlConfigurationProvider(config_dir),
        events,
        task_queue=queue,
        attachments=store,
    )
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


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"pixels"
PNG_DATA = base64.b64encode(PNG_BYTES).decode()


def _png(name: str = "screenshot.png", mime_type: str = "image/png", data: str = PNG_DATA) -> dict:
    return {"name": name, "mimeType": mime_type, "data": data}


async def test_lists_projects_with_repositories(api):
    projects = (await api.get("/projects")).json()
    assert [p["name"] for p in projects] == ["platform-ops"]
    assert projects[0]["repository"].endswith("origin.git")
    assert projects[0]["profile"] == "private-development"


async def test_projects_report_default_branch(api):
    projects = (await api.get("/projects")).json()
    assert projects[0]["defaultBranch"] == "main"


async def test_lists_profiles_with_role_models(api):
    profiles = (await api.get("/profiles")).json()
    planner = {"name": "local-planner", "model": "planner"}
    coder = {"name": "local-coder", "model": "coder"}
    assert profiles == [
        {
            "name": "private-development",
            "roles": {"planner": "planner", "implementer": "coder", "reviewer": "planner"},
            "choices": {
                "planner": [planner, coder],
                "implementer": [coder, planner],
                "reviewer": [planner, coder],
            },
        }
    ]
    assert (await api.get("/profiles", params={"namespace": "other"})).json() == []


async def test_unknown_profile_is_refused(api):
    body = {"project": "platform-ops", "objective": "Do it", "profile": "missing"}
    response = await api.post("/runs", json=body)
    assert response.status_code == 422
    assert "missing" in response.text


async def test_a_run_can_choose_a_permitted_model_per_role(api):
    body = {"project": "platform-ops", "objective": "Do it", "models": {"implementer": "nope"}}
    refused = await api.post("/runs", json=body)
    assert refused.status_code == 422
    assert "nope is not permitted for implementer" in refused.text

    body["models"] = {"implementer": "local-planner"}
    run = (await api.post("/runs", json=body)).json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    assert await pending_decision(api, path) == "plan-1"
    assert (await api.post(f"{path}/stop")).status_code == 202


async def wait_for_phase(api, path: str, phase: str) -> dict:
    for _ in range(100):
        status = (await api.get(path)).json()
        if status["phase"] == phase:
            return status
        await asyncio.sleep(0.1)
    raise AssertionError(f"never reached {phase}")


async def test_message_revises_plan_and_events_replay(api):
    run = (await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})).json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    assert await pending_decision(api, path) == "plan-1"

    body = {"text": "Also add a summary", "clientMessageId": "m-1"}
    assert (await api.post(f"{path}/messages", json=body)).status_code == 202
    assert await pending_decision(api, path) == "plan-2"
    assert (await api.post(f"{path}/stop")).status_code == 202
    await wait_for_phase(api, path, "Stopped")

    replay = (await api.get(f"{path}/events", params={"follow": False})).text
    assert "event: request\n" in replay
    assert '"clientMessageId":"m-1"' in replay
    assert "event: decision.answered\n" in replay
    assert (await api.post(f"{path}/messages", json={"text": "late"})).status_code == 409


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
    assert listed[run["uid"]]["status"]["phase"] == "Rejected"


async def test_listed_finished_run_reports_its_phase(api):
    run = (await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})).json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    assert await pending_decision(api, path) == "plan-1"
    assert (await api.post(f"{path}/stop")).status_code == 202
    await wait_for_phase(api, path, "Stopped")

    listed = {r["uid"]: r for r in (await api.get("/runs")).json()}
    assert listed[run["uid"]]["execution"] == "COMPLETED"
    assert listed[run["uid"]]["status"] is not None
    assert listed[run["uid"]]["status"]["phase"] == "Stopped"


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


async def test_event_stream_sends_keepalives_while_idle():
    release = asyncio.Event()

    async def source():
        await release.wait()
        yield RunEvent(run="r", seq=1, at=datetime.now(UTC), kind="phase", message="Done")

    stream = _sse(source(), keepalive=0.01)
    assert await anext(stream) == ": ping\n\n"
    release.set()
    chunks = [chunk async for chunk in stream]
    assert chunks[-1].startswith("id: 1\nevent: phase\n")


async def test_decisions_refuse_models_the_gate_does_not_offer(api):
    run = (await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})).json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    decision_id = await pending_decision(api, path)

    body = {"approved": True, "model": "anything"}
    response = await api.post(f"{path}/decisions/{decision_id}", json=body)

    assert response.status_code == 422
    assert "not permitted" in response.json()["detail"]
    assert (await api.post(f"{path}/stop")).status_code == 202


async def test_continuing_an_unknown_parent_is_unprocessable(api):
    body = {"project": "platform-ops", "objective": "Do it", "continues": "absent"}
    response = await api.post("/runs", json=body)
    assert response.status_code == 422
    assert "no run with that id exists" in response.text


async def test_continuing_a_running_parent_is_conflict(api):
    parent = (
        await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})
    ).json()
    path = f"/runs/{parent['namespace']}/{parent['uid']}"
    assert await pending_decision(api, path) == "plan-1"

    body = {"project": "platform-ops", "objective": "Do more", "continues": parent["uid"]}
    response = await api.post("/runs", json=body)
    assert response.status_code == 409
    assert "still running" in response.text


async def test_continuing_a_finished_run_succeeds_and_is_listed(api):
    parent = (
        await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})
    ).json()
    path = f"/runs/{parent['namespace']}/{parent['uid']}"
    assert await pending_decision(api, path) == "plan-1"
    assert (await api.post(f"{path}/stop")).status_code == 202
    parent_status = await wait_for_phase(api, path, "Stopped")

    body = {"project": "platform-ops", "objective": "Do more", "continues": parent["uid"]}
    created = await api.post("/runs", json=body)
    assert created.status_code == 201
    child = created.json()
    assert child["continues"] == parent["uid"]
    child_path = f"/runs/{child['namespace']}/{child['uid']}"

    for _ in range(100):
        status = (await api.get(child_path)).json()
        if status.get("workspace"):
            break
        await asyncio.sleep(0.1)
    assert status["workspace"]["base"], "the child must start from the parent's base commit"
    assert status["workspace"]["base"] == parent_status["workspace"]["base"]

    listed = {r["uid"]: r for r in (await api.get("/runs")).json()}
    assert listed[child["uid"]]["continues"] == parent["uid"]
    assert (await api.post(f"{child_path}/stop")).status_code == 202


async def test_continuing_a_parent_without_a_result_recovers_its_base_from_the_status(api, env):
    parent = (
        await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})
    ).json()
    path = f"/runs/{parent['namespace']}/{parent['uid']}"
    assert await pending_decision(api, path) == "plan-1"
    base = (await api.get(path)).json()["workspace"]["base"]
    assert base

    handle = env.client.get_workflow_handle(f"epochvane/{parent['namespace']}/{parent['uid']}")
    memo = await (await handle.describe()).memo()
    assert memo["base"] == ""
    await handle.terminate()
    with pytest.raises(WorkflowFailureError):
        await handle.result()

    body = {"project": "platform-ops", "objective": "Do more", "continues": parent["uid"]}
    created = await api.post("/runs", json=body)
    assert created.status_code == 201, created.text
    child = created.json()
    child_path = f"/runs/{child['namespace']}/{child['uid']}"
    assert await pending_decision(api, child_path) == "plan-1"
    status = (await api.get(child_path)).json()
    assert status["workspace"]["base"] == base
    assert (await api.post(f"{child_path}/stop")).status_code == 202


async def test_a_run_publishes_to_a_named_branch(api):
    body = {"project": "platform-ops", "objective": "Do it", "branch": "architect-step-3"}
    created = await api.post("/runs", json=body)
    assert created.status_code == 201
    run = created.json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    assert await pending_decision(api, path) == "plan-1"
    assert (await api.get(path)).json()["workspace"]["branch"] == "architect-step-3"
    assert (await api.post(f"{path}/stop")).status_code == 202


async def test_the_default_branch_is_refused(api):
    response = await api.post(
        "/runs", json={"project": "platform-ops", "objective": "Do it", "branch": "main"}
    )
    assert response.status_code == 422
    assert "default branch" in response.text


async def test_an_invalid_branch_name_is_refused(api):
    response = await api.post(
        "/runs", json={"project": "platform-ops", "objective": "Do it", "branch": "a..b"}
    )
    assert response.status_code == 422


async def test_a_branch_with_a_foreign_commit_is_refused(api, origin, tmp_path):
    git = Git()
    workspace = await git.clone(str(origin), "main", "taken", tmp_path / "stranger")
    Path(workspace.path, "new.txt").write_text("hello\n")
    await git.commit(workspace, "Add file")
    await git.push(workspace)

    response = await api.post(
        "/runs", json={"project": "platform-ops", "objective": "Do it", "branch": "taken"}
    )
    assert response.status_code == 422
    assert "not in main" in response.text


async def test_update_from_base_without_continues_is_refused(api):
    response = await api.post(
        "/runs",
        json={"project": "platform-ops", "objective": "Do it", "updateFromBase": True},
    )
    assert response.status_code == 422


async def test_branch_with_continues_is_refused(api):
    response = await api.post(
        "/runs",
        json={
            "project": "platform-ops",
            "objective": "Do it",
            "branch": "architect-step-3",
            "continues": "absent",
        },
    )
    assert response.status_code == 422


async def test_starting_with_an_image_stores_it_and_reports_it_without_its_data(api, tmp_path):
    created = await api.post(
        "/runs",
        json={"project": "platform-ops", "objective": "Do it", "attachments": [_png()]},
    )
    assert created.status_code == 201, created.text
    run = created.json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    assert await pending_decision(api, path) == "plan-1"

    files = list((tmp_path / "attachments" / run["uid"]).iterdir())
    assert len(files) == 1
    assert files[0].read_bytes() == PNG_BYTES

    replay = (await api.get(f"{path}/events", params={"follow": False})).text
    assert "event: request\n" in replay
    assert '"name":"screenshot.png"' in replay
    assert '"mimeType":"image/png"' in replay
    assert f'"size":{len(PNG_BYTES)}' in replay
    assert PNG_DATA not in replay
    assert (await api.post(f"{path}/stop")).status_code == 202
    await wait_for_phase(api, path, "Stopped")


async def test_starting_with_a_bad_image_is_refused_without_a_new_run(api):
    before = {r["uid"] for r in (await api.get("/runs")).json()}
    oversized = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"x" * (10 * 1024 * 1024 + 1 - 8)).decode()
    cases = [
        ([_png(mime_type="image/svg+xml")], "image/svg+xml"),
        ([_png() for _ in range(9)], "at most 8 images"),
        ([_png(name="huge.png", data=oversized)], "at most 10 MB"),
    ]
    for attachments, phrase in cases:
        response = await api.post(
            "/runs",
            json={"project": "platform-ops", "objective": "Do it", "attachments": attachments},
        )
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert isinstance(detail, str)
        assert phrase in detail
        assert {r["uid"] for r in (await api.get("/runs")).json()} == before


async def test_a_message_with_an_image_is_accepted_and_a_bad_one_goes_on(api):
    run = (await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})).json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    assert await pending_decision(api, path) == "plan-1"

    bad = await api.post(
        f"{path}/messages",
        json={"text": "Use this", "attachments": [_png(mime_type="image/svg+xml")]},
    )
    assert bad.status_code == 422
    assert isinstance(bad.json()["detail"], str)
    assert "only PNG, JPEG, WebP and GIF" in bad.json()["detail"]
    assert await pending_decision(api, path) == "plan-1"

    good = await api.post(
        f"{path}/messages",
        json={"text": "Use this", "attachments": [_png()]},
    )
    assert good.status_code == 202, good.text
    assert await pending_decision(api, path) == "plan-2"
    assert (await api.post(f"{path}/stop")).status_code == 202
    await wait_for_phase(api, path, "Stopped")

    replay = (await api.get(f"{path}/events", params={"follow": False})).text
    assert "event: guidance\n" in replay
    assert '"name":"screenshot.png"' in replay
    assert '"mimeType":"image/png"' in replay
    assert f'"size":{len(PNG_BYTES)}' in replay
    assert PNG_DATA not in replay


async def test_a_continuing_run_keeps_the_parent_image(api, tmp_path):
    parent = (
        await api.post(
            "/runs",
            json={"project": "platform-ops", "objective": "Do it", "attachments": [_png()]},
        )
    ).json()
    path = f"/runs/{parent['namespace']}/{parent['uid']}"
    assert await pending_decision(api, path) == "plan-1"
    assert (await api.post(f"{path}/stop")).status_code == 202
    await wait_for_phase(api, path, "Stopped")

    created = await api.post(
        "/runs",
        json={"project": "platform-ops", "objective": "Do more", "continues": parent["uid"]},
    )
    assert created.status_code == 201, created.text
    child = created.json()
    child_path = f"/runs/{child['namespace']}/{child['uid']}"
    assert await pending_decision(api, child_path) == "plan-1"

    parent_files = sorted(p.name for p in (tmp_path / "attachments" / parent["uid"]).iterdir())
    child_files = sorted(p.name for p in (tmp_path / "attachments" / child["uid"]).iterdir())
    assert child_files == parent_files
    assert (tmp_path / "attachments" / child["uid"] / child_files[0]).read_bytes() == PNG_BYTES
    assert (await api.post(f"{child_path}/stop")).status_code == 202
    await wait_for_phase(api, child_path, "Stopped")


async def test_a_refused_start_with_an_image_leaves_no_directory(api, tmp_path):
    response = await api.post(
        "/runs",
        json={
            "project": "platform-ops",
            "objective": "Do it",
            "continues": "absent",
            "attachments": [_png()],
        },
    )
    assert response.status_code == 422
    assert "no run with that id exists" in response.text
    root = tmp_path / "attachments"
    assert not root.exists() or not list(root.iterdir())


async def test_change_request_of_a_run(api, monkeypatch):
    from epochvane.scm import ChangeRequest, GitError

    asked = []

    async def look_up(repository, branch, env):
        asked.append(branch)
        if len(asked) == 2:
            raise GitError("gh failed: Could not resolve to a Repository")
        if len(asked) == 3:
            return None
        return ChangeRequest(
            number=7, url="https://x.test/7", title="t", state="merged", checks="passing"
        )

    monkeypatch.setattr("epochvane.orchestration.activities.change_request_for", look_up)
    body = {"project": "platform-ops", "objective": "x", "branch": "basket"}
    created = (await api.post("/runs", json=body)).json()
    path = f"/runs/epochvane/{created['uid']}/change-request"

    found = await api.get(path)
    assert (found.status_code, found.json()["state"]) == (200, "merged")
    assert asked == ["basket"]
    refused = await api.get(path)
    assert refused.status_code == 502
    assert "Could not resolve" in refused.json()["detail"]
    assert (await api.get(path)).json() is None
    assert (await api.get("/runs/epochvane/nope/change-request")).status_code == 404

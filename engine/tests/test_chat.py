import asyncio
import base64
import json
import shutil
import subprocess
import uuid

import httpx
import pytest
import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment

from epochvane.api import create_app
from epochvane.attachments import AttachmentStore
from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore
from epochvane.models import ModelProxy
from epochvane.orchestration import RunActivities, build_worker
from epochvane.runtimes import AgentReply, AgentRequest, AgentUsage, ScriptedRuntime, Shell
from epochvane.sandboxes import ExecResult, LocalSandboxProvider, Sandbox

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def env():
    async with await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter,
        dev_server_existing_path=shutil.which("temporal"),
    ) as environment:
        yield environment


class FakeArchitectRuntime(ScriptedRuntime):
    def __init__(self):
        self.canned: str | None = None
        self.prompts: list[str] = []

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        self.prompts.append(request.prompt)
        if (
            self.canned is not None
            and request.role == "planner"
            and request.prompt.startswith("You are the architect in a chat about finished work.")
        ):
            return AgentReply(text=self.canned, usage=AgentUsage(input=7, output=2))
        return await super().run(request, sandbox, shell)


@pytest.fixture
def runtime():
    return FakeArchitectRuntime()


@pytest_asyncio.fixture(loop_scope="module")
async def api(env, config_dir, tmp_path, origin, runtime):
    for file in sorted(config_dir.glob("*.yaml")):
        text = file.read_text()
        text = text.replace("plan: Required", "plan: NotRequired")
        text = text.replace("push: Required", "push: OnRequest")
        text = text.replace("provider: Git", "provider: GitHub")
        text = text.replace(f"url: {origin}", f"url: file://localhost{origin}")
        file.write_text(text)
    queue = f"test-{uuid.uuid4()}"
    events = JsonlEventStore(tmp_path / "events")
    store = AttachmentStore(tmp_path / "attachments")
    activities = RunActivities(
        runtimes={"scripted": runtime},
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


@pytest.fixture
def gh(monkeypatch):
    record = {"commands": [], "existing": "[]"}

    async def fake(command, cwd, env=None):
        record["commands"].append(tuple(command))
        if "create" in command:
            return ExecResult(exit_code=0, stdout="https://example.test/pr/8\n", stderr="")
        if "list" in command:
            return ExecResult(exit_code=0, stdout=record["existing"], stderr="")
        return ExecResult(exit_code=0, stdout="", stderr="")

    monkeypatch.setattr("epochvane.scm.pull_requests.run_process", fake)
    return record


def rewrite(config_dir, old: str, new: str) -> None:
    for file in sorted(config_dir.glob("*.yaml")):
        text = file.read_text()
        if old in text:
            file.write_text(text.replace(old, new))


async def wait_for_phase(api, path: str, phase: str) -> dict:
    for _ in range(100):
        status = (await api.get(path)).json()
        if status["phase"] == phase:
            return status
        await asyncio.sleep(0.1)
    raise AssertionError(f"never reached {phase}")


async def pending_decision(api, path: str) -> str:
    for _ in range(100):
        status = (await api.get(path)).json()
        if status.get("pendingDecision"):
            return status["pendingDecision"]["id"]
        await asyncio.sleep(0.1)
    raise AssertionError("no pending decision")


async def completed_run(api) -> str:
    created = await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})
    assert created.status_code == 201, created.text
    run = created.json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    await wait_for_phase(api, path, "Completed")
    return path


async def test_publish_push_only(api, gh, origin):
    path = await completed_run(api)

    response = await api.post(f"{path}/publish", json={"pullRequest": False})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pushed"] is True
    assert body["url"] is None
    assert body["error"] is None
    assert body["branch"]
    assert gh["commands"] == []
    remote = subprocess.run(
        ["git", "-C", str(origin), "branch", "--list", body["branch"]],
        capture_output=True,
        text=True,
        check=True,
    )
    assert remote.stdout.strip() == body["branch"]


async def test_publish_opens_pull_request(api, gh):
    gh["existing"] = "[]"
    path = await completed_run(api)

    response = await api.post(f"{path}/publish", json={"pullRequest": True})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pushed"] is True
    assert body["url"].endswith("/pr/8")
    assert any("list" in command for command in gh["commands"])
    assert any("create" in command for command in gh["commands"])


async def test_publish_reuses_pull_request(api, gh):
    gh["existing"] = '[{"url":"https://example.test/pr/7"}]'
    path = await completed_run(api)

    response = await api.post(f"{path}/publish", json={"pullRequest": True})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pushed"] is True
    assert body["url"].endswith("/pr/7")
    assert any("list" in command for command in gh["commands"])
    assert not any("create" in command for command in gh["commands"])


async def test_publish_refuses_a_running_run(api, config_dir):
    rewrite(config_dir, "plan: NotRequired", "plan: Required")
    created = await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})
    assert created.status_code == 201, created.text
    run = created.json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    assert await pending_decision(api, path) == "plan-1"

    response = await api.post(f"{path}/publish", json={"pullRequest": False})

    assert response.status_code == 409
    assert "still running" in response.json()["detail"]
    assert (await api.post(f"{path}/stop")).status_code == 202
    await wait_for_phase(api, path, "Stopped")


async def test_publish_refuses_a_finished_run_whose_workspace_is_gone(api, tmp_path):
    path = await completed_run(api)
    for child in (tmp_path / "workspaces").iterdir():
        shutil.rmtree(child)

    response = await api.post(f"{path}/publish", json={"pullRequest": False})

    assert response.status_code == 409
    assert "workspace" in response.json()["detail"]


async def test_publish_refuses_a_push_denied_run(api, config_dir):
    rewrite(config_dir, "push: OnRequest", "push: Denied")
    path = await completed_run(api)

    response = await api.post(f"{path}/publish", json={"pullRequest": False})

    assert response.status_code == 422
    assert "denies pushing" in response.json()["detail"]


async def test_publish_refuses_a_pull_request_denied_run(api, config_dir):
    rewrite(config_dir, "push: OnRequest", "push: OnRequest\n    pullRequest: Denied")
    path = await completed_run(api)

    response = await api.post(f"{path}/publish", json={"pullRequest": True})

    assert response.status_code == 422
    assert "denies change requests" in response.json()["detail"]


async def test_publish_unknown_run_is_not_found(api):
    response = await api.post("/runs/epochvane/absent/publish", json={})

    assert response.status_code == 404
    assert response.json()["detail"]


def _uid(path: str) -> str:
    return path.strip("/").split("/")[-1]


async def _route(api, runtime, path: str, message: str, payload: dict) -> httpx.Response:
    runtime.canned = json.dumps(payload)
    return await api.post(
        "/chats/route",
        json={
            "run": _uid(path),
            "message": message,
            "summary": "Wrote EPOCHVANE.md.",
            "plan": "Write EPOCHVANE.md",
            "files": ["EPOCHVANE.md"],
            "clientMessageId": "m-route",
        },
    )


async def test_chats_route_returns_each_kind(api, runtime):
    path = await completed_run(api)
    before = len((await api.get("/runs")).json())

    cases = [
        ({"kind": "answer", "reply": "It wrote EPOCHVANE.md."}, "What did you change?"),
        (
            {
                "kind": "publish",
                "reply": "Pushing the branch and opening a PR.",
                "pullRequest": True,
            },
            "Create a PR.",
        ),
        ({"kind": "change", "reply": "I will make that small change."}, "Fix the typo."),
        (
            {"kind": "update", "reply": "Merging main into the branch."},
            "Resolve the conflicts with main.",
        ),
        ({"kind": "work", "reply": "Starting a new run for that."}, "Rework everything."),
    ]
    for payload, message in cases:
        response = await _route(api, runtime, path, message, payload)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["kind"] == payload["kind"]
        assert body["reply"] == payload["reply"]
        assert body["error"] is None
        if payload["kind"] == "publish":
            assert body["pullRequest"] is True
        assert len((await api.get("/runs")).json()) == before
    streamed = await api.get(f"{path}/events", params={"follow": False})
    stored = [
        json.loads(line.removeprefix("data: "))
        for line in streamed.text.splitlines()
        if line.startswith("data: ")
    ]
    assert [event["message"] for event in stored if event["kind"] == "chat.message"] == [
        message for _payload, message in cases
    ]
    assert [event["kind"] for event in stored if event["kind"].startswith("chat.")] == [
        kind for _payload, _message in cases for kind in ("chat.message", "chat.reply")
    ]


async def test_chats_route_garbled_reply_falls_back_to_work(api, runtime):
    path = await completed_run(api)
    runtime.canned = "not json"

    response = await api.post(
        "/chats/route", json={"run": _uid(path), "message": "What did you do?"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kind"] == "work"
    assert body["reply"] == (
        "I could not work out what kind of request this is, so I am treating it "
        "as new work and planning it."
    )
    assert body["error"]
    streamed = await api.get(f"{path}/events", params={"follow": False})
    assert streamed.status_code == 200, streamed.text
    stored = [
        json.loads(line.removeprefix("data: "))
        for line in streamed.text.splitlines()
        if line.startswith("data: ")
    ]
    assert [event["kind"] for event in stored if event["kind"].startswith("chat.")] == [
        "chat.message",
        "chat.reply",
    ]
    messages = [event for event in stored if event["kind"] == "chat.message"]
    assert messages[0]["message"] == "What did you do?"
    assert messages[0]["step"] == "route"
    assert messages[0]["data"]["clientMessageId"]
    replies = [event for event in stored if event["kind"] == "chat.reply"]
    assert [reply["message"] for reply in replies] == [body["reply"]]
    assert replies[0]["step"] == "route"


async def test_chats_route_refuses_a_running_run(api, config_dir):
    rewrite(config_dir, "plan: NotRequired", "plan: Required")
    created = await api.post("/runs", json={"project": "platform-ops", "objective": "Do it"})
    assert created.status_code == 201, created.text
    run = created.json()
    path = f"/runs/{run['namespace']}/{run['uid']}"
    assert await pending_decision(api, path) == "plan-1"

    response = await api.post("/chats/route", json={"run": run["uid"], "message": "Hello?"})

    assert response.status_code == 409
    assert "still running" in response.json()["detail"]
    assert (await api.post(f"{path}/stop")).status_code == 202
    await wait_for_phase(api, path, "Stopped")


async def test_chats_route_unknown_run_is_not_found(api):
    response = await api.post("/chats/route", json={"run": "absent", "message": "Hello?"})

    assert response.status_code == 404
    assert response.json()["detail"]


async def test_chats_route_change_follow_through_skips_planning(api, runtime):
    path = await completed_run(api)
    response = await _route(
        api, runtime, path, "Fix the typo.", {"kind": "change", "reply": "I will fix that typo."}
    )
    assert response.status_code == 200, response.text
    assert response.json()["kind"] == "change"
    assert response.json()["error"] is None
    planner_before = sum(
        1 for prompt in runtime.prompts if prompt.startswith("You are the planner.")
    )

    created = await api.post(
        "/runs",
        json={
            "project": "platform-ops",
            "objective": "Fix the typo.",
            "continues": _uid(path),
            "skipPlanning": True,
        },
    )
    assert created.status_code == 201, created.text
    run = created.json()
    new_path = f"/runs/{run['namespace']}/{run['uid']}"
    await wait_for_phase(api, new_path, "Completed")

    planner_after = sum(
        1 for prompt in runtime.prompts if prompt.startswith("You are the planner.")
    )
    assert planner_after == planner_before


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"pixels"
PNG_DATA = base64.b64encode(PNG_BYTES).decode()


def _png(name: str = "screenshot.png", mime_type: str = "image/png") -> dict:
    return {"name": name, "mimeType": mime_type, "data": PNG_DATA}


def _stored_chat_events(api_response_text: str) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in api_response_text.splitlines()
        if line.startswith("data: ")
    ]


async def test_chats_route_with_an_image_gives_the_router_its_path(api, runtime, tmp_path):
    path = await completed_run(api)
    runtime.canned = json.dumps({"kind": "answer", "reply": "That screenshot is noted."})

    response = await api.post(
        "/chats/route",
        json={
            "run": _uid(path),
            "message": "Make it look like this screenshot.",
            "attachments": [_png()],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["kind"] == "answer"
    stored = list((tmp_path / "attachments" / _uid(path)).iterdir())
    assert len(stored) == 1
    assert stored[0].read_bytes() == PNG_BYTES
    assert any(
        prompt.startswith("You are the architect in a chat about finished work.")
        and str(stored[0].resolve()) in prompt
        for prompt in runtime.prompts
    )
    streamed = await api.get(f"{path}/events", params={"follow": False})
    stored_events = _stored_chat_events(streamed.text)
    messages = [event for event in stored_events if event["kind"] == "chat.message"]
    assert len(messages) == 1
    assert messages[0]["message"] == "Make it look like this screenshot."
    assert messages[0]["data"]["attachments"] == [
        {"name": "screenshot.png", "mimeType": "image/png", "size": len(PNG_BYTES)}
    ]
    assert PNG_DATA not in streamed.text


async def test_chats_route_with_an_unsupported_image_is_refused(api, runtime):
    path = await completed_run(api)

    response = await api.post(
        "/chats/route",
        json={
            "run": _uid(path),
            "message": "Make it look like this.",
            "attachments": [_png(mime_type="image/svg+xml")],
        },
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, str)
    assert "only PNG, JPEG, WebP and GIF" in detail


async def test_chats_route_image_reaches_a_continuing_runs_planner(api, runtime, tmp_path):
    path = await completed_run(api)
    runtime.canned = json.dumps({"kind": "work", "reply": "Starting a new run for that."})

    response = await api.post(
        "/chats/route",
        json={
            "run": _uid(path),
            "message": "Rework the page like this screenshot.",
            "attachments": [_png()],
        },
    )
    assert response.status_code == 200, response.text
    filename = next((tmp_path / "attachments" / _uid(path)).iterdir()).name

    created = await api.post(
        "/runs",
        json={
            "project": "platform-ops",
            "objective": "Rework the page like this screenshot.",
            "continues": _uid(path),
        },
    )
    assert created.status_code == 201, created.text
    child = created.json()
    await wait_for_phase(api, f"/runs/{child['namespace']}/{child['uid']}", "Completed")

    child_file = tmp_path / "attachments" / child["uid"] / filename
    assert child_file.read_bytes() == PNG_BYTES
    assert any(
        prompt.startswith("You are the planner.") and str(child_file.resolve()) in prompt
        for prompt in runtime.prompts
    )

import base64
import json
from pathlib import Path

from epochvane.agents import PlannedTask, Validation
from epochvane.attachments import Attachment, AttachmentStore, AttachmentUpload
from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore
from epochvane.models import ModelProxy
from epochvane.orchestration import RunActivities
from epochvane.orchestration.contract import (
    CheckInput,
    ReviewInput,
    RouteInput,
    StepInput,
    TaskInput,
)
from epochvane.resolution import Continuation, RunResolver
from epochvane.resources import AgentRun
from epochvane.runtimes import AgentReply, AgentRequest, Shell
from epochvane.sandboxes import LocalSandboxProvider, Sandbox, SandboxRequest

PNG = b"\x89PNG\r\n\x1a\n" + b"pixels"


class _Runtime:
    def __init__(self):
        self.requests = []
        self.sandboxes = []

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        self.requests.append(request)
        self.sandboxes.append(sandbox)
        if "architect in a chat" in request.prompt:
            text = json.dumps({"kind": "answer", "reply": "Seen.", "pullRequest": False})
        elif "checking one finished task" in request.prompt:
            text = json.dumps({"decision": "accept", "summary": "Looks good."})
        elif "You are the reviewer." in request.prompt:
            text = json.dumps({"approved": True, "summary": "Good.", "issues": [], "repeats": []})
        elif "You are the planner." in request.prompt:
            text = json.dumps(
                {
                    "summary": "Plan",
                    "tasks": [
                        {"title": "First", "instructions": "Do it", "files": [], "test": "true"}
                    ],
                }
            )
        else:
            text = "done"
        return AgentReply(text=text)


class _RecordingSandboxes:
    def __init__(self):
        self._local = LocalSandboxProvider()
        self.requests = []

    async def claim(self, request: SandboxRequest) -> Sandbox:
        self.requests.append(request)
        return await self._local.claim(request)

    async def exec(self, sandbox, argv, env=None, timeout=None, on_line=None):
        return await self._local.exec(sandbox, argv, env=env, timeout=timeout, on_line=on_line)

    async def release(self, sandbox) -> None:
        return await self._local.release(sandbox)


def _save(store: AttachmentStore, uid: str = "u-1") -> Attachment:
    return store.save(
        uid,
        [
            AttachmentUpload(
                name="shot.png",
                mime_type="image/png",
                data=base64.b64encode(PNG).decode(),
            )
        ],
    )[0]


def _vision(snapshot, role_name, vision):
    roles = dict(snapshot.roles)
    role = roles[role_name]
    roles[role_name] = role.model_copy(
        update={"model": role.model.model_copy(update={"vision": vision})}
    )
    return snapshot.model_copy(update={"roles": roles})


async def _prepared(config_dir, origin, tmp_path, *, with_store=True, sandboxes=None):
    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    store = AttachmentStore(tmp_path / "attachments") if with_store else None
    attachment = _save(store) if store is not None else None
    if attachment is not None:
        snapshot = snapshot.model_copy(update={"attachments": (attachment,)})
    runtime = _Runtime()
    events = JsonlEventStore(tmp_path / "events")
    activities = RunActivities(
        runtimes={"scripted": runtime},
        sandboxes=sandboxes or LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=events,
        gateway=ModelProxy(EnvSecretResolver({}), "http://proxy"),
        attachments=store,
    )
    workspace = await activities.prepare_workspace(snapshot)
    return snapshot, activities, events, workspace, runtime, store, attachment


def _full_path(store: AttachmentStore, attachment: Attachment) -> str:
    return str(store.directory("u-1") / attachment.file)


async def test_plan_prompt_contains_image_path(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace, runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path
    )

    await activities.plan(StepInput(snapshot=snapshot, workspace=workspace))

    assert _full_path(store, attachment) in runtime.requests[-1].prompt


async def test_check_task_prompt_contains_image_path(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace, runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path
    )
    Path(workspace.path, "first.txt").write_text("first\n")
    checkpoint = await activities._git.checkpoint(workspace, "epochvane: first")
    assert checkpoint is not None
    base = await activities.task_base(StepInput(snapshot=snapshot, workspace=workspace))

    await activities.check_task(
        CheckInput(
            snapshot=snapshot,
            workspace=workspace,
            task=PlannedTask(id="task-01", title="First", instructions="Do it"),
            base=base,
            test=Validation(passed=True, report="ok"),
        )
    )

    assert _full_path(store, attachment) in runtime.requests[-1].prompt


async def test_review_prompt_contains_image_path(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace, runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path
    )
    Path(workspace.path, "hello.txt").write_text("hello\n")

    await activities.review(
        ReviewInput(
            snapshot=snapshot,
            workspace=workspace,
            validation=Validation(passed=True, report="ok"),
        )
    )

    assert _full_path(store, attachment) in runtime.requests[-1].prompt


async def test_implementer_without_vision_gets_no_path(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace, runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path
    )
    task = PlannedTask(id="task-01", title="First", instructions="Do it", test="true")

    await activities.implement(TaskInput(snapshot=snapshot, workspace=workspace, task=task))

    assert _full_path(store, attachment) not in runtime.requests[-1].prompt
    assert attachment.file not in runtime.requests[-1].prompt


async def test_implementer_with_vision_gets_path(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace, runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path
    )
    snapshot = _vision(snapshot, "implementer", True)
    task = PlannedTask(id="task-01", title="First", instructions="Do it", test="true")

    await activities.implement(TaskInput(snapshot=snapshot, workspace=workspace, task=task))

    assert _full_path(store, attachment) in runtime.requests[-1].prompt


async def test_implementer_without_vision_with_steered_attachment_gets_path(
    config_dir, origin, tmp_path
):
    snapshot, activities, _events, workspace, runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path
    )
    snapshot = snapshot.model_copy(update={"attachments": ()})
    task = PlannedTask(id="task-01", title="First", instructions="Do it", test="true")

    await activities.implement(
        TaskInput(snapshot=snapshot, workspace=workspace, task=task, attachments=(attachment,))
    )

    assert _full_path(store, attachment) in runtime.requests[-1].prompt


async def test_validate_sandbox_has_no_attachments_path(config_dir, origin, tmp_path):
    sandboxes = _RecordingSandboxes()
    snapshot, activities, _events, workspace, _runtime, _store, _attachment = await _prepared(
        config_dir, origin, tmp_path, sandboxes=sandboxes
    )

    await activities.validate(StepInput(snapshot=snapshot, workspace=workspace))

    assert sandboxes.requests
    assert sandboxes.requests[0].attachments_path is None


async def test_route_gives_path_and_stores_attachment_metadata(config_dir, origin, tmp_path):
    snapshot, activities, events, workspace, runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path
    )

    await activities.route(
        RouteInput(
            snapshot=snapshot,
            workspace=workspace,
            message="Make it like this",
            attachments=(attachment,),
        )
    )

    assert _full_path(store, attachment) in runtime.requests[-1].prompt
    stored = [event for event in events.read(snapshot.uid) if event.kind == "chat.message"]
    assert len(stored) == 1
    assert stored[0].message == "Make it like this"
    assert stored[0].data["attachments"] == [
        {"name": "shot.png", "mimeType": "image/png", "size": len(PNG)}
    ]
    assert (
        base64.b64encode(PNG).decode()
        not in (tmp_path / "events" / f"{snapshot.uid}.jsonl").read_text()
    )


async def test_continue_workspace_inherits_parent_images(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace, _runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path
    )
    child = snapshot.model_copy(
        update={
            "uid": "u-2",
            "run": snapshot.run.model_copy(update={"continues": "u-1"}),
            "continuation": Continuation(
                parent_uid="u-1", branch=workspace.branch, base=workspace.base
            ),
        }
    )

    await activities.continue_workspace(child)

    assert [path.name for path in store.paths("u-2")] == [path.name for path in store.paths("u-1")]
    assert (store.directory("u-2") / attachment.file).read_bytes() == PNG


async def test_without_store_behaves_as_before(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace, runtime, store, attachment = await _prepared(
        config_dir, origin, tmp_path, with_store=False
    )

    assert store is None
    assert attachment is None
    assert snapshot.attachments == ()
    await activities.plan(StepInput(snapshot=snapshot, workspace=workspace))

    assert "attached images" not in runtime.requests[-1].prompt

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from temporalio.exceptions import ApplicationError

from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore
from epochvane.models import ModelProxy
from epochvane.orchestration import RunActivities
from epochvane.orchestration.activities import ROUTE_FALLBACK, WORKSPACE_GONE
from epochvane.orchestration.contract import FinishInput, PublishInput, RouteInput
from epochvane.resolution import ChangeSummary, Continuation, RunResolver
from epochvane.resources import AgentRun
from epochvane.resources.project import Repository
from epochvane.runtimes import (
    AgentReply,
    AgentRequest,
    AgentUsage,
    FailureKind,
    RuntimeFailure,
    ScriptedRuntime,
    Shell,
)
from epochvane.sandboxes import ExecResult, LocalSandboxProvider, Sandbox
from epochvane.scm import GitError


async def test_finish_commits_without_pushing(config_dir, origin, tmp_path):
    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    activities = RunActivities(
        runtimes={},
        sandboxes=LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=JsonlEventStore(tmp_path / "events"),
    )
    workspace = await activities.prepare_workspace(snapshot)
    Path(workspace.path, "hello.txt").write_text("hello\n")

    closing = await activities.finish(
        FinishInput(snapshot=snapshot, workspace=workspace, summary="Added a file.")
    )

    assert "hello.txt" in closing.message
    assert [change.path for change in closing.files] == ["hello.txt"]
    log = subprocess.run(
        [
            "git",
            "--git-dir",
            workspace.git_dir,
            "log",
            "-1",
            "--format=%s",
            workspace.branch,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert log.stdout.strip() == "Write a report"
    remote = subprocess.run(
        ["git", "-C", str(origin), "branch", "--list", workspace.branch],
        capture_output=True,
        text=True,
        check=True,
    )
    assert remote.stdout == ""


async def test_finish_after_publish_says_new_changes_are_not_pushed(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace = await _prepared(config_dir, origin, tmp_path)
    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace, pull_request=True)
    )
    assert publication.pushed

    child = snapshot.model_copy(
        update={
            "uid": "u-2",
            "run": snapshot.run.model_copy(update={"continues": "u-1"}),
            "continuation": Continuation(
                parent_uid="u-1", branch=workspace.branch, base=workspace.base
            ),
        }
    )
    child_workspace = await activities.continue_workspace(child)
    assert child_workspace.branch == workspace.branch
    Path(child_workspace.path, "hello.txt").write_text("hello, changed\n")

    closing = await activities.finish(
        FinishInput(snapshot=child, workspace=child_workspace, summary="Changed hello.txt.")
    )

    assert "hello.txt" in closing.message
    assert "These new changes have not been pushed yet" in closing.message
    assert "update the branch or its open pull request" in closing.message
    assert "Nothing has been pushed" not in closing.message
    remote = subprocess.run(
        ["git", "-C", str(origin), "branch", "--list", workspace.branch],
        capture_output=True,
        text=True,
        check=True,
    )
    assert remote.stdout.strip() == workspace.branch


async def _prepared(config_dir, origin, tmp_path, *, branch: str | None = None):
    spec = {"projectRef": "platform-ops", "objective": "Write a report"}
    if branch is not None:
        spec["branch"] = branch
    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec=spec,
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    events = JsonlEventStore(tmp_path / "events")
    activities = RunActivities(
        runtimes={},
        sandboxes=LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=events,
    )
    workspace = await activities.prepare_workspace(snapshot)
    Path(workspace.path, "hello.txt").write_text("hello\n")
    return snapshot, activities, events, workspace


async def test_publish_on_request_push_only(config_dir, origin, tmp_path):
    snapshot, activities, events, workspace = await _prepared(config_dir, origin, tmp_path)

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace)
    )

    assert publication.pushed
    assert publication.url is None
    assert publication.error is None
    remote = subprocess.run(
        ["git", "-C", str(origin), "branch", "--list", workspace.branch],
        capture_output=True,
        text=True,
        check=True,
    )
    assert remote.stdout.strip() == workspace.branch
    stored = [event for event in events.read(snapshot.uid) if event.kind == "publication"]
    assert len(stored) == 1
    assert stored[0].message == workspace.branch


async def test_publish_with_branch_pushes_checkpoint_chain(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace = await _prepared(
        config_dir, origin, tmp_path, branch="architect-step-3"
    )
    assert workspace.branch == "architect-step-3"
    checkpoint = await activities._git.checkpoint(workspace, "task-01")
    assert checkpoint is not None

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace)
    )

    assert publication.branch == "architect-step-3"
    listed = subprocess.run(
        ["git", "-C", str(origin), "branch", "--list", "architect-step-3"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert listed.stdout.strip() == "architect-step-3"
    head = subprocess.run(
        ["git", "-C", str(origin), "rev-parse", "architect-step-3"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert head.stdout.strip() == checkpoint.commit


async def test_publish_with_branch_opens_pull_request_from_branch(
    config_dir, origin, tmp_path, monkeypatch
):
    snapshot, activities, _events, workspace = await _prepared(
        config_dir, origin, tmp_path, branch="architect-step-3"
    )
    snapshot = snapshot.model_copy(
        update={
            "project": snapshot.project.model_copy(
                update={
                    "repository": Repository(
                        provider="GitHub",
                        url=f"file://localhost{origin}",
                        default_branch="main",
                    )
                }
            )
        }
    )
    commands = []

    async def fake_run_process(command, cwd, env=None):
        commands.append(list(command))
        if "list" in command:
            return ExecResult(exit_code=0, stdout="[]", stderr="")
        return ExecResult(exit_code=0, stdout="https://example.test/pr/8\n", stderr="")

    monkeypatch.setattr("epochvane.scm.pull_requests.run_process", fake_run_process)

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace, pull_request=True)
    )

    assert publication.pushed
    assert publication.url == "https://example.test/pr/8"
    create = next(command for command in commands if "create" in command)
    assert create[create.index("--head") + 1] == "architect-step-3"


async def test_publish_without_branch_pushes_one_commit(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace = await _prepared(config_dir, origin, tmp_path)
    checkpoint = await activities._git.checkpoint(workspace, "task-01")
    assert checkpoint is not None

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace)
    )

    assert publication.pushed
    count = subprocess.run(
        ["git", "-C", str(origin), "rev-list", "--count", f"main..{workspace.branch}"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert count.stdout.strip() == "1"
    head = subprocess.run(
        ["git", "-C", str(origin), "rev-parse", workspace.branch],
        capture_output=True,
        text=True,
        check=True,
    )
    assert head.stdout.strip() != checkpoint.commit


async def test_publish_on_request_opens_change_request(config_dir, origin, tmp_path, monkeypatch):
    snapshot, activities, events, workspace = await _prepared(config_dir, origin, tmp_path)
    opened = []

    async def find(*_args, **_kwargs):
        return None

    async def open_pull_request(*args, **kwargs):
        opened.append(kwargs)
        return "https://example.test/pull/1"

    monkeypatch.setattr("epochvane.orchestration.activities.find_change_request", find)
    monkeypatch.setattr("epochvane.orchestration.activities.open_pull_request", open_pull_request)

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace, pull_request=True)
    )

    assert publication.pushed
    assert publication.url == "https://example.test/pull/1"
    assert len(opened) == 1
    assert opened[0]["draft"] == (snapshot.run.publication.mode != "MergeRequest")
    stored = [event for event in events.read(snapshot.uid) if event.kind == "publication"]
    assert len(stored) == 1
    assert stored[0].message == "https://example.test/pull/1"


async def test_publish_on_request_uses_change_summary(config_dir, origin, tmp_path, monkeypatch):
    snapshot, activities, _events, workspace = await _prepared(config_dir, origin, tmp_path)
    opened = []

    async def find(*_args, **_kwargs):
        return None

    async def open_pull_request(*args, **_kwargs):
        opened.append(args)
        return "https://example.test/pull/1"

    monkeypatch.setattr("epochvane.orchestration.activities.find_change_request", find)
    monkeypatch.setattr("epochvane.orchestration.activities.open_pull_request", open_pull_request)

    publication = await activities.publish_on_request(
        PublishInput(
            snapshot=snapshot,
            workspace=workspace,
            pull_request=True,
            change=ChangeSummary(
                title="Write the report",
                latest="Write the report",
                summary="Added a report draft.",
                changes=("Write the report",),
                request="Write a report",
            ),
        )
    )

    assert publication.pushed
    assert publication.url == "https://example.test/pull/1"
    assert len(opened) == 1
    assert opened[0][2] == "Write the report"
    assert "Added a report draft." in opened[0][3]
    assert "- Write the report" in opened[0][3]


async def test_publish_on_request_falls_back_to_objective(
    config_dir, origin, tmp_path, monkeypatch
):
    snapshot, activities, _events, workspace = await _prepared(config_dir, origin, tmp_path)
    opened = []

    async def find(*_args, **_kwargs):
        return None

    async def open_pull_request(*args, **_kwargs):
        opened.append(args)
        return "https://example.test/pull/1"

    monkeypatch.setattr("epochvane.orchestration.activities.find_change_request", find)
    monkeypatch.setattr("epochvane.orchestration.activities.open_pull_request", open_pull_request)

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace, pull_request=True)
    )

    assert publication.pushed
    assert publication.url == "https://example.test/pull/1"
    assert len(opened) == 1
    assert opened[0][2] == "Write a report"
    assert "epochvane:" not in opened[0][2]
    assert snapshot.run_name not in opened[0][2].split()


async def test_publish_on_request_redacts_change_summary(config_dir, origin, tmp_path, monkeypatch):
    snapshot, activities, _events, workspace = await _prepared(config_dir, origin, tmp_path)
    opened = []

    async def find(*_args, **_kwargs):
        return None

    async def open_pull_request(*args, **_kwargs):
        opened.append(args)
        return "https://example.test/pull/1"

    monkeypatch.setattr("epochvane.orchestration.activities.find_change_request", find)
    monkeypatch.setattr("epochvane.orchestration.activities.open_pull_request", open_pull_request)

    publication = await activities.publish_on_request(
        PublishInput(
            snapshot=snapshot,
            workspace=workspace,
            pull_request=True,
            change=ChangeSummary(
                title="Write the report",
                latest="Write the report",
                summary="Used ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 to fetch data.",
                changes=("Write the report",),
                request="Write a report",
            ),
        )
    )

    assert publication.pushed
    assert publication.url == "https://example.test/pull/1"
    assert len(opened) == 1
    assert "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" not in opened[0][3]
    assert "[redacted]" in opened[0][3]


async def test_publish_on_request_reuses_change_request(config_dir, origin, tmp_path, monkeypatch):
    snapshot, activities, _events, workspace = await _prepared(config_dir, origin, tmp_path)

    async def find(*_args, **_kwargs):
        return "https://example.test/pull/2"

    async def open_pull_request(*_args, **_kwargs):
        raise AssertionError("open_pull_request must not be called")

    monkeypatch.setattr("epochvane.orchestration.activities.find_change_request", find)
    monkeypatch.setattr("epochvane.orchestration.activities.open_pull_request", open_pull_request)

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace, pull_request=True)
    )

    assert publication.pushed
    assert publication.url == "https://example.test/pull/2"


async def test_publish_on_request_lookup_failure_redacts_error(
    config_dir, origin, tmp_path, monkeypatch
):
    snapshot, activities, events, workspace = await _prepared(config_dir, origin, tmp_path)

    async def find(*_args, **_kwargs):
        raise GitError("gh failed: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")

    async def open_pull_request(*_args, **_kwargs):
        raise AssertionError("open_pull_request must not be called")

    monkeypatch.setattr("epochvane.orchestration.activities.find_change_request", find)
    monkeypatch.setattr("epochvane.orchestration.activities.open_pull_request", open_pull_request)

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace, pull_request=True)
    )

    assert publication.pushed
    assert publication.error == "gh failed: [redacted]"
    stored = [event for event in events.read(snapshot.uid) if event.kind == "publication"]
    assert len(stored) == 1
    assert "ghp_" not in stored[0].message
    assert stored[0].message.endswith("gh failed: [redacted]")


async def test_publish_on_request_open_failure_redacts_error(
    config_dir, origin, tmp_path, monkeypatch
):
    snapshot, activities, events, workspace = await _prepared(config_dir, origin, tmp_path)

    async def find(*_args, **_kwargs):
        return None

    async def open_pull_request(*_args, **_kwargs):
        raise GitError("glab failed: ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")

    monkeypatch.setattr("epochvane.orchestration.activities.find_change_request", find)
    monkeypatch.setattr("epochvane.orchestration.activities.open_pull_request", open_pull_request)

    publication = await activities.publish_on_request(
        PublishInput(snapshot=snapshot, workspace=workspace, pull_request=True)
    )

    assert publication.pushed
    assert publication.error == "glab failed: [redacted]"
    stored = [event for event in events.read(snapshot.uid) if event.kind == "publication"]
    assert len(stored) == 1
    assert "ghp_" not in stored[0].message
    assert stored[0].message.endswith("glab failed: [redacted]")


async def test_publish_on_request_missing_workspace(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace = await _prepared(config_dir, origin, tmp_path)
    shutil.rmtree(workspace.path)
    shutil.rmtree(workspace.git_dir)

    with pytest.raises(ApplicationError) as raised:
        await activities.publish_on_request(
            PublishInput(snapshot=snapshot, workspace=workspace, pull_request=True)
        )

    assert raised.value.type == WORKSPACE_GONE
    assert raised.value.non_retryable


class _RouteRuntime(ScriptedRuntime):
    def __init__(self, reply_text: str):
        self.reply_text = reply_text
        self.requests = []

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        self.requests.append(request)
        return AgentReply(text=self.reply_text, usage=AgentUsage(input=7, output=2))


async def _routed(config_dir, origin, tmp_path, runtime):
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
    Path(workspace.path, "hello.txt").write_text("hello\n")
    return snapshot, activities, events, workspace


async def test_route_answer_stores_exchange_and_usage(config_dir, origin, tmp_path):
    runtime = _RouteRuntime(json.dumps({"kind": "answer", "reply": "It changed hello.txt."}))
    snapshot, activities, events, workspace = await _routed(config_dir, origin, tmp_path, runtime)

    route = await activities.route(
        RouteInput(
            snapshot=snapshot,
            workspace=workspace,
            message="What did you change?",
            summary="Added hello.txt.",
            plan="Write hello.txt",
            files=("hello.txt",),
            client_message_id="m-1",
        )
    )

    assert route.kind == "answer"
    assert route.reply == "It changed hello.txt."
    assert len(runtime.requests) == 1
    assert runtime.requests[0].read_only is True
    assert runtime.requests[0].role == "planner"
    stored = events.read(snapshot.uid)
    messages = [event for event in stored if event.kind == "chat.message"]
    replies = [event for event in stored if event.kind == "chat.reply"]
    usage = [event for event in stored if event.kind == "usage"]
    assert len(messages) == 1
    assert messages[0].message == "What did you change?"
    assert messages[0].step == "route"
    assert messages[0].data == {"clientMessageId": "m-1"}
    assert len(replies) == 1
    assert replies[0].message == "It changed hello.txt."
    assert replies[0].role == "planner"
    assert replies[0].step == "route"
    assert len(usage) == 1
    assert usage[0].step == "route"


async def test_route_publish_stores_exchange(config_dir, origin, tmp_path):
    runtime = _RouteRuntime(
        json.dumps(
            {
                "kind": "publish",
                "reply": "Pushing the branch and opening a PR.",
                "pullRequest": True,
            }
        )
    )
    snapshot, activities, events, workspace = await _routed(config_dir, origin, tmp_path, runtime)

    route = await activities.route(
        RouteInput(
            snapshot=snapshot,
            workspace=workspace,
            message="Create a PR.",
            client_message_id="m-2",
        )
    )

    assert route.kind == "publish"
    assert route.pull_request is True
    stored = events.read(snapshot.uid)
    assert [event.kind for event in stored if event.kind.startswith("chat.")] == [
        "chat.message",
        "chat.reply",
    ]
    usage = [event for event in stored if event.kind == "usage"]
    assert len(usage) == 1
    assert usage[0].step == "route"


async def test_route_work_stores_message_and_reply(config_dir, origin, tmp_path):
    runtime = _RouteRuntime(json.dumps({"kind": "work", "reply": "Starting a new run for that."}))
    snapshot, activities, events, workspace = await _routed(config_dir, origin, tmp_path, runtime)

    route = await activities.route(
        RouteInput(
            snapshot=snapshot,
            workspace=workspace,
            message="Rework everything.",
            client_message_id="m-work",
        )
    )

    assert route.kind == "work"
    stored = events.read(snapshot.uid)
    assert [event.kind for event in stored if event.kind.startswith("chat.")] == [
        "chat.message",
        "chat.reply",
    ]
    messages = [event for event in stored if event.kind == "chat.message"]
    assert messages[0].message == "Rework everything."
    assert messages[0].step == "route"
    assert messages[0].data == {"clientMessageId": "m-work"}
    replies = [event for event in stored if event.kind == "chat.reply"]
    assert len(replies) == 1
    assert replies[0].message == "Starting a new run for that."
    assert replies[0].role == "planner"
    assert replies[0].step == "route"
    assert len([event for event in stored if event.kind == "usage"]) == 1


async def test_route_change_stores_message_and_reply(config_dir, origin, tmp_path):
    runtime = _RouteRuntime(json.dumps({"kind": "change", "reply": "I will fix that typo."}))
    snapshot, activities, events, workspace = await _routed(config_dir, origin, tmp_path, runtime)

    route = await activities.route(
        RouteInput(
            snapshot=snapshot,
            workspace=workspace,
            message="Fix the typo.",
            client_message_id="m-change",
        )
    )

    assert route.kind == "change"
    stored = events.read(snapshot.uid)
    assert [event.kind for event in stored if event.kind.startswith("chat.")] == [
        "chat.message",
        "chat.reply",
    ]
    messages = [event for event in stored if event.kind == "chat.message"]
    assert messages[0].message == "Fix the typo."
    assert messages[0].step == "route"
    assert messages[0].data == {"clientMessageId": "m-change"}
    replies = [event for event in stored if event.kind == "chat.reply"]
    assert len(replies) == 1
    assert replies[0].message == "I will fix that typo."


async def test_route_fallback_stores_message_and_reply(config_dir, origin, tmp_path):
    runtime = _RouteRuntime("not json")
    snapshot, activities, events, workspace = await _routed(config_dir, origin, tmp_path, runtime)

    await activities.route_fallback(
        RouteInput(
            snapshot=snapshot,
            workspace=workspace,
            message="Rewrite the whole report.",
            client_message_id="m-fallback",
        )
    )

    stored = events.read(snapshot.uid)
    assert [event.kind for event in stored if event.kind.startswith("chat.")] == [
        "chat.message",
        "chat.reply",
    ]
    messages = [event for event in stored if event.kind == "chat.message"]
    assert messages[0].message == "Rewrite the whole report."
    assert messages[0].step == "route"
    assert messages[0].data == {"clientMessageId": "m-fallback"}
    replies = [event for event in stored if event.kind == "chat.reply"]
    assert replies[0].message == ROUTE_FALLBACK
    assert replies[0].role == "planner"
    assert replies[0].step == "route"


class _SessionedRouteRuntime(ScriptedRuntime):
    def __init__(self):
        self.requests = []
        self._pr_attempts = 0

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        self.requests.append(request)
        if "What did you change?" in request.prompt:
            request.on_session("ses-first")
            return AgentReply(text=json.dumps({"kind": "answer", "reply": "It changed hello.txt."}))
        if "Create a PR." in request.prompt:
            self._pr_attempts += 1
            if self._pr_attempts == 1:
                raise RuntimeFailure("crash at startup", FailureKind.RUNTIME_CRASH)
            return AgentReply(
                text=json.dumps(
                    {"kind": "publish", "reply": "Pushing the branch.", "pullRequest": True}
                )
            )
        raise AssertionError(request.prompt)


async def test_route_retry_without_a_session_does_not_resume_an_earlier_message(
    config_dir, origin, tmp_path, monkeypatch
):
    runtime = _SessionedRouteRuntime()
    snapshot, activities, _events, workspace = await _routed(config_dir, origin, tmp_path, runtime)
    previous = iter(
        [{}, {}, {"detail": "", "session": None, "partial": "", "failure": "runtime_crash"}]
    )
    monkeypatch.setattr(
        "epochvane.orchestration.activities._previous_attempt", lambda: next(previous)
    )

    first = await activities.route(
        RouteInput(
            snapshot=snapshot,
            workspace=workspace,
            message="What did you change?",
            client_message_id="m-1",
        )
    )
    assert first.kind == "answer"

    with pytest.raises(ApplicationError):
        await activities.route(
            RouteInput(
                snapshot=snapshot,
                workspace=workspace,
                message="Create a PR.",
                client_message_id="m-2",
            )
        )

    retry = await activities.route(
        RouteInput(
            snapshot=snapshot,
            workspace=workspace,
            message="Create a PR.",
            client_message_id="m-2",
        )
    )

    assert retry.kind == "publish"
    assert runtime.requests[-1].session_id is None
    assert "Create a PR." in runtime.requests[-1].prompt
    assert "Continue from where you left off" not in runtime.requests[-1].prompt


async def test_route_unparseable_reply_raises_application_error(config_dir, origin, tmp_path):
    runtime = _RouteRuntime("not json")
    snapshot, activities, _events, workspace = await _routed(config_dir, origin, tmp_path, runtime)

    with pytest.raises(ApplicationError):
        await activities.route(
            RouteInput(snapshot=snapshot, workspace=workspace, message="What did you do?")
        )

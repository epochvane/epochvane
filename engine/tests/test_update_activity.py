import subprocess
from pathlib import Path

import pytest
from temporalio.exceptions import ApplicationError

from epochvane.config import YamlConfigurationProvider
from epochvane.events import JsonlEventStore
from epochvane.orchestration import RunActivities
from epochvane.orchestration.contract import MergeInput, PublishInput, StepInput
from epochvane.resolution import RunResolver
from epochvane.resources import AgentRun
from epochvane.sandboxes import LocalSandboxProvider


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


def _advance_main(origin, tmp_path, filename, content):
    clone = tmp_path / "main-clone"
    subprocess.run(
        ["git", "clone", "--quiet", str(origin), str(clone)], check=True, capture_output=True
    )
    Path(clone, filename).write_text(content)
    subprocess.run(["git", "-C", str(clone), "add", "--all"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(clone),
            "-c",
            "user.name=Epochvane",
            "-c",
            "user.email=epochvane@localhost",
            "commit",
            "--quiet",
            "-m",
            f"advance main with {filename}",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(clone), "push", "--quiet", str(origin), "main"],
        check=True,
        capture_output=True,
    )


def _git(workspace, *args, check=True):
    return subprocess.run(
        ["git", "--git-dir", workspace.git_dir, *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _parents(workspace):
    return _git(workspace, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()


async def test_merge_base_clean_merge_records_update_checkpoint(config_dir, origin, tmp_path):
    snapshot, activities, events, workspace = await _prepared(config_dir, origin, tmp_path)
    _advance_main(origin, tmp_path, "main.txt", "from main\n")

    merge = await activities.merge_base(StepInput(snapshot=snapshot, workspace=workspace))

    assert merge.status == "merged"
    parents = _parents(workspace)
    assert len(parents) == 3
    assert parents[2] == merge.base
    assert _git(workspace, "show", "HEAD:hello.txt").stdout == "hello\n"
    stored = [
        event
        for event in events.read(snapshot.uid)
        if event.kind == "checkpoint" and event.step == "update"
    ]
    assert len(stored) == 1


async def test_merge_base_keeps_checkpoint_as_ancestor_for_requested_branch(
    config_dir, origin, tmp_path
):
    snapshot, activities, _events, workspace = await _prepared(
        config_dir, origin, tmp_path, branch="architect-step-3"
    )
    checkpoint = await activities._git.checkpoint(workspace, "task-01")
    assert checkpoint is not None
    _advance_main(origin, tmp_path, "main.txt", "from main\n")

    merge = await activities.merge_base(StepInput(snapshot=snapshot, workspace=workspace))

    assert merge.status == "merged"
    assert len(_parents(workspace)) == 3
    ancestor = _git(
        workspace, "merge-base", "--is-ancestor", checkpoint.commit, "HEAD", check=False
    )
    assert ancestor.returncode == 0


async def test_merge_base_conflicts_block_publish_until_commit_merge(config_dir, origin, tmp_path):
    snapshot, activities, _events, workspace = await _prepared(config_dir, origin, tmp_path)
    _advance_main(origin, tmp_path, "hello.txt", "hello from main\n")

    merge = await activities.merge_base(StepInput(snapshot=snapshot, workspace=workspace))

    assert merge.status == "conflicts"
    assert merge.files == ("hello.txt",)
    with pytest.raises(ApplicationError):
        await activities.publish_on_request(PublishInput(snapshot=snapshot, workspace=workspace))

    Path(workspace.path, "hello.txt").write_text("hello\nhello from main\n")
    resolved = await activities.commit_merge(
        MergeInput(snapshot=snapshot, workspace=workspace, files=("hello.txt",))
    )

    assert resolved.status == "merged"
    assert _git(workspace, "rev-parse", "HEAD^2").stdout.strip() == resolved.base
    assert _git(workspace, "show", "HEAD:hello.txt").stdout == "hello\nhello from main\n"

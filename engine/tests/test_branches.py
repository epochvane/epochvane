from pathlib import Path

import pytest
from temporalio.exceptions import ApplicationError

from epochvane.events import JsonlEventStore
from epochvane.orchestration import RunActivities
from epochvane.orchestration.contract import BranchCheck
from epochvane.resources.project import Repository
from epochvane.sandboxes import LocalSandboxProvider
from epochvane.scm import Git


def _activities(tmp_path):
    return RunActivities(
        runtimes={},
        sandboxes=LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=JsonlEventStore(tmp_path / "events"),
    )


async def test_check_branch_absent_branch_is_allowed(tmp_path, origin):
    verdict = await _activities(tmp_path).check_branch(
        BranchCheck(repository=Repository(provider="Git", url=str(origin)), branch="new-branch")
    )

    assert verdict.refusal is None


async def test_check_branch_with_own_commit_is_refused(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "taken", tmp_path / "ws")
    Path(workspace.path, "new.txt").write_text("hello\n")
    await git.commit(workspace, "Add file")
    await git.push(workspace)

    verdict = await _activities(tmp_path).check_branch(
        BranchCheck(repository=Repository(provider="Git", url=str(origin)), branch="taken")
    )

    assert verdict.refusal is not None
    assert "taken" in verdict.refusal
    assert "not in main" in verdict.refusal


async def test_check_branch_unreadable_repository_raises(tmp_path):
    with pytest.raises(ApplicationError):
        await _activities(tmp_path).check_branch(
            BranchCheck(
                repository=Repository(provider="Git", url=str(tmp_path / "missing.git")),
                branch="whatever",
            )
        )

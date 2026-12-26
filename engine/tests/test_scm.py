import os
import shutil
import subprocess
from pathlib import Path

import pytest

from epochvane.resources.project import Repository
from epochvane.sandboxes import ExecResult
from epochvane.scm import (
    CHECKPOINT_REF,
    CONTINUED_REF,
    ContinuationWorkspaceError,
    Git,
    GitError,
    LegacyWorkspaceError,
    Workspace,
    find_change_request,
    pull_request_command,
)
from epochvane.scm.pull_requests import repository_location


async def test_clone_diff_commit_push(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    assert workspace == await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")

    (Path(workspace.path) / "new.txt").write_text("hello\n")
    assert "+hello" in await git.diff(workspace)

    commit = await git.commit(workspace, "Add file")
    assert commit
    assert await git.commit(workspace, "Nothing") is None
    assert await git.unpublished(workspace) == commit

    await git.push(workspace)
    branches = subprocess.run(
        ["git", "-C", origin, "branch", "--list", "epochvane/test"], capture_output=True, text=True
    )
    assert "epochvane/test" in branches.stdout


async def test_branch_pushed_detects_the_remote_branch(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/pushed", tmp_path / "ws")
    assert await git.branch_pushed(workspace) is False
    (Path(workspace.path) / "new.txt").write_text("hello\n")
    await git.commit(workspace, "Add file")
    await git.push(workspace)
    assert await git.branch_pushed(workspace) is True


async def test_has_foreign_commits_absent_branch_returns_false(tmp_path, origin):
    assert await Git().has_foreign_commits(str(origin), "main", "absent") is False


async def test_has_foreign_commits_branch_at_base_returns_false(tmp_path, origin):
    _git(origin, "branch", "same", "main")
    assert await Git().has_foreign_commits(str(origin), "main", "same") is False


async def test_has_foreign_commits_stale_branch_returns_false(tmp_path, origin):
    _git(origin, "branch", "stale", "main")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "--quiet", str(origin), str(clone))
    (clone / "advanced.txt").write_text("advanced\n")
    _git(clone, "add", ".")
    _git(
        clone,
        "-c",
        "user.name=x",
        "-c",
        "user.email=x@localhost",
        "commit",
        "--quiet",
        "-m",
        "advance main",
    )
    _git(clone, "push", "origin", "main")
    assert await Git().has_foreign_commits(str(origin), "main", "stale") is False


async def test_has_foreign_commits_branch_with_own_commit_returns_true(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "foreign", tmp_path / "ws")
    (Path(workspace.path) / "new.txt").write_text("hello\n")
    await git.commit(workspace, "Add file")
    await git.push(workspace)
    assert await git.has_foreign_commits(str(origin), "main", "foreign") is True


async def test_has_foreign_commits_nonexistent_repository_raises(tmp_path):
    with pytest.raises(GitError):
        await Git().has_foreign_commits(str(tmp_path / "missing.git"), "main", "whatever")


async def test_changes_lists_new_files_against_the_base(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/changes", tmp_path / "ws")
    assert await git.changes(workspace) == ()

    (Path(workspace.path) / "new.txt").write_text("one\ntwo\n")
    assert [(c.path, c.added, c.removed) for c in await git.changes(workspace)] == [
        ("new.txt", 2, 0)
    ]


async def test_checkpoints_chain_on_a_private_ref_and_leave_the_branch(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    assert await git.checkpoint(workspace, "nothing yet") is None

    (Path(workspace.path) / "new.txt").write_text("one\ntwo\n")
    first = await git.checkpoint(workspace, "task-01")
    assert first is not None
    assert first.ref == CHECKPOINT_REF
    assert first.git_dir == workspace.git_dir
    assert [(f.path, f.added, f.removed) for f in first.files] == [("new.txt", 2, 0)]
    assert await git.checkpoint(workspace, "unchanged") is None

    (Path(workspace.path) / "new.txt").write_text("one\n")
    second = await git.checkpoint(workspace, "task-02")
    assert second is not None
    assert [(f.path, f.added, f.removed) for f in second.files] == [("new.txt", 1, 0)]

    def rev(*args: str) -> str:
        cmd = ["git", "--git-dir", workspace.git_dir, "rev-parse", *args]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()

    assert rev(f"{second.commit}^") == first.commit
    assert rev(f"{first.commit}^") == workspace.base
    assert rev("HEAD") == workspace.base
    assert await git.unpublished(workspace) is None
    commit = await git.commit(workspace, "publish")
    assert rev(f"{commit}^") == workspace.base


async def test_advance_to_checkpoint_moves_branch_and_head_to_latest_checkpoint(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")

    (Path(workspace.path) / "new.txt").write_text("one\ntwo\n")
    first = await git.checkpoint(workspace, "task-01")
    assert first is not None
    (Path(workspace.path) / "new.txt").write_text("one\ntwo\nthree\n")
    second = await git.checkpoint(workspace, "task-02")
    assert second is not None

    await git.advance_to_checkpoint(workspace)

    def rev(*args: str) -> str:
        cmd = ["git", "--git-dir", workspace.git_dir, "rev-parse", *args]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()

    assert rev("HEAD") == second.commit
    assert rev(f"refs/heads/{workspace.branch}") == second.commit
    assert await git.commit(workspace, "publish") is None
    assert await git.unpublished(workspace) == second.commit


async def test_advance_to_checkpoint_without_checkpoint_leaves_head_at_base(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")

    await git.advance_to_checkpoint(workspace)

    def rev(*args: str) -> str:
        cmd = ["git", "--git-dir", workspace.git_dir, "rev-parse", *args]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()

    assert rev("HEAD") == workspace.base
    assert await git.unpublished(workspace) is None


async def test_advance_to_checkpoint_with_cancelled_changes_leaves_head_at_base(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")

    (Path(workspace.path) / "new.txt").write_text("one\n")
    assert await git.checkpoint(workspace, "task-01") is not None
    (Path(workspace.path) / "new.txt").unlink()
    assert await git.checkpoint(workspace, "task-02") is not None

    await git.advance_to_checkpoint(workspace)

    def rev(*args: str) -> str:
        cmd = ["git", "--git-dir", workspace.git_dir, "rev-parse", *args]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()

    assert rev("HEAD") == workspace.base
    assert await git.unpublished(workspace) is None


async def test_last_checkpoint_and_diff_since(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    assert await git.last_checkpoint(workspace) == workspace.base

    (Path(workspace.path) / "one.txt").write_text("one\n")
    first = await git.checkpoint(workspace, "task-01")
    assert first is not None
    assert await git.last_checkpoint(workspace) == first.commit

    (Path(workspace.path) / "two.txt").write_text("two\n")
    since = await git.diff(workspace, since=first.commit)
    assert "two.txt" in since
    assert "one.txt" not in since

    full = await git.diff(workspace)
    assert "one.txt" in full
    assert "two.txt" in full


async def _parent_with_checkpoint(git, origin, tmp_path):
    parent = await git.clone(str(origin), "main", "epochvane/parent", tmp_path / "parent")
    (Path(parent.path) / "new.txt").write_text("one\ntwo\n")
    checkpoint = await git.checkpoint(parent, "task-01")
    assert checkpoint is not None
    return parent, checkpoint


async def test_continue_from_starts_on_the_parent_branch_with_checkpoint_files(tmp_path, origin):
    git = Git()
    parent, checkpoint = await _parent_with_checkpoint(git, origin, tmp_path)

    child = await git.continue_from(str(origin), "main", parent, tmp_path / "child")
    assert child.branch == "epochvane/parent"
    assert child.base == parent.base
    files = sorted(p.name for p in Path(child.path).iterdir())
    assert "new.txt" in files
    assert (Path(child.path) / "new.txt").read_text() == "one\ntwo\n"

    def rev(*args: str) -> str:
        cmd = ["git", "--git-dir", child.git_dir, "rev-parse", *args]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()

    assert rev("HEAD") == parent.base
    assert rev(CONTINUED_REF) == checkpoint.commit
    assert rev(CHECKPOINT_REF) == checkpoint.commit
    assert await git.unpublished(child) is None

    (Path(child.path) / "new.txt").write_text("one\n")
    second = await git.checkpoint(child, "task-02")
    assert second is not None
    assert rev(f"{second.commit}^") == checkpoint.commit
    assert rev("HEAD") == parent.base

    commit = await git.commit(child, "publish")
    assert rev(f"{commit}^") == parent.base


async def test_continue_from_is_idempotent(tmp_path, origin):
    git = Git()
    parent, _ = await _parent_with_checkpoint(git, origin, tmp_path)
    dest = tmp_path / "child"
    first = await git.continue_from(str(origin), "main", parent, dest)
    second = await git.continue_from(str(origin), "main", parent, dest)
    assert first == second


async def test_continue_from_refuses_a_parent_without_a_workspace(tmp_path, origin):
    git = Git()
    parent, _ = await _parent_with_checkpoint(git, origin, tmp_path)
    shutil.rmtree(parent.git_dir)
    with pytest.raises(ContinuationWorkspaceError, match="left no workspace"):
        await git.continue_from(str(origin), "main", parent, tmp_path / "child")


def _log(git_dir: str, base: str, branch: str) -> list[str]:
    result = subprocess.run(
        [
            "git",
            "--git-dir",
            git_dir,
            "log",
            "--format=%s",
            f"{base}..refs/heads/{branch}",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


async def test_continue_from_a_published_parent_keeps_the_published_history(tmp_path, origin):
    git = Git()
    parent, _checkpoint = await _parent_with_checkpoint(git, origin, tmp_path)
    commit = await git.commit(parent, "publish")
    assert commit
    await git.push(parent)

    child = await git.continue_from(str(origin), "main", parent, tmp_path / "child")
    assert child.branch == "epochvane/parent"
    assert child.base == parent.base

    def rev(git_dir: str, *args: str) -> str:
        cmd = ["git", "--git-dir", git_dir, "rev-parse", *args]
        return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.strip()

    assert rev(child.git_dir, "HEAD") == commit
    assert (Path(child.path) / "new.txt").read_text() == "one\ntwo\n"
    assert _log(child.git_dir, parent.base, parent.branch) == ["publish"]

    (Path(child.path) / "new.txt").write_text("one\n")
    await git.commit(child, "follow-up")
    await git.push(child)
    assert _log(str(origin), parent.base, parent.branch) == ["follow-up", "publish"]


async def test_continue_from_refuses_a_branch_with_foreign_commits(tmp_path, origin):
    git = Git()
    parent, _ = await _parent_with_checkpoint(git, origin, tmp_path)
    (Path(parent.path) / "new.txt").write_text("one\n")
    commit = await git.commit(parent, "extra work")
    assert commit
    await git.push(parent)

    subprocess.run(
        ["git", "--git-dir", str(origin), "update-ref", "-d", f"refs/heads/{parent.branch}"],
        check=True,
        capture_output=True,
    )

    stranger = await git.clone(str(origin), "main", parent.branch, tmp_path / "stranger")
    (Path(stranger.path) / "new.txt").write_text("one\ntwo\n")
    await git.commit(stranger, "someone else's commit")
    await git.push(stranger)

    with pytest.raises(ContinuationWorkspaceError, match="refuse to build on it"):
        await git.continue_from(str(origin), "main", parent, tmp_path / "child")


async def test_continue_from_refuses_a_parent_whose_branch_is_missing(tmp_path, origin):
    git = Git()
    parent, _ = await _parent_with_checkpoint(git, origin, tmp_path)
    subprocess.run(
        ["git", "--git-dir", parent.git_dir, "update-ref", "-d", f"refs/heads/{parent.branch}"],
        check=True,
        capture_output=True,
    )

    with pytest.raises(ContinuationWorkspaceError, match="branch is missing"):
        await git.continue_from(str(origin), "main", parent, tmp_path / "child")


async def test_find_change_request_reads_the_open_url(monkeypatch):
    from epochvane.scm import pull_requests

    calls = []

    async def fake_run_process(command, cwd, env=None):
        calls.append(list(command))
        if "list" in command:
            return ExecResult(
                exit_code=0, stdout='[{"url":"https://example.test/pr/7"}]\n', stderr=""
            )
        return ExecResult(exit_code=0, stdout="https://example.test/pr/8\n", stderr="")

    monkeypatch.setattr(pull_requests, "run_process", fake_run_process)
    repository = Repository(provider="GitHub", url="git@github.com:acme/app.git")
    workspace = Workspace(path="/w", branch="epochvane/x", base="abc")

    assert await find_change_request(repository, workspace) == "https://example.test/pr/7"
    assert calls[0][:6] == ["gh", "pr", "list", "--repo", "github.com/acme/app", "--head"]

    async def none(command, cwd, env=None):
        return ExecResult(exit_code=0, stdout="[]\n", stderr="")

    monkeypatch.setattr(pull_requests, "run_process", none)
    assert await find_change_request(repository, workspace) is None


async def test_find_change_request_reads_a_gitlab_merge_request(monkeypatch):
    from epochvane.scm import pull_requests

    calls = []

    async def fake_run_process(command, cwd, env=None):
        calls.append(list(command))
        return ExecResult(
            exit_code=0,
            stdout='[{"iid":12,"state":"opened","web_url":"https://gitlab.example.com/group/sub/app/-/merge_requests/12"}]\n',
            stderr="",
        )

    monkeypatch.setattr(pull_requests, "run_process", fake_run_process)
    repository = Repository(provider="GitLab", url="https://gitlab.example.com/group/sub/app.git")
    workspace = Workspace(path="/w", branch="epochvane/x", base="abc")

    assert (
        await find_change_request(repository, workspace)
        == "https://gitlab.example.com/group/sub/app/-/merge_requests/12"
    )
    command = calls[0]
    assert command[:7] == [
        "glab",
        "mr",
        "list",
        "--repo",
        "https://gitlab.example.com/group/sub/app",
        "--source-branch",
        "epochvane/x",
    ]
    assert "--state" not in command


def test_pull_request_commands():
    workspace = Workspace(path="/w", branch="epochvane/x", base="abc")

    def command(provider: str, url: str) -> list[str] | None:
        repository = Repository(provider=provider, url=url, default_branch="main")
        return pull_request_command(repository, workspace, "t", "b", draft=True)

    github = command("GitHub", "git@github.com:acme/app.git")
    gitlab = command("GitLab", "https://gitlab.example.com/group/sub/app.git")
    assert github[:6] == ["gh", "pr", "create", "--draft", "--repo", "github.com/acme/app"]
    assert gitlab[:6] == [
        "glab",
        "mr",
        "create",
        "--draft",
        "--repo",
        "https://gitlab.example.com/group/sub/app",
    ]
    assert command("Git", "git@example.com:a/b.git") is None


@pytest.mark.parametrize(
    ("url", "location"),
    [
        ("git@gitlab.com:group/app.git", ("gitlab.com", "group/app")),
        (
            "ssh://git@gitlab.example.com:2222/group/sub/app.git",
            ("gitlab.example.com", "group/sub/app"),
        ),
        ("https://token@github.com/acme/app", ("github.com", "acme/app")),
        ("https://github.com/acme/app.git/", ("github.com", "acme/app")),
    ],
)
def test_repository_location(url, location):
    assert repository_location(url) == location


def test_repository_location_rejects_paths():
    with pytest.raises(GitError):
        repository_location("/srv/repos/app.git")


def _plant(script: Path, marker: Path) -> str:
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    return str(script)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


async def test_git_dir_lives_outside_the_worktree(tmp_path, origin):
    workspace = await Git().clone(str(origin), "main", "b", tmp_path / "ws")
    assert workspace.git_dir == str(tmp_path / "ws.git")
    assert (tmp_path / "ws" / ".git").read_text().strip() == f"gitdir: {tmp_path / 'ws.git'}"


async def test_hooks_and_config_in_the_git_dir_do_not_run(tmp_path, origin):
    git, marker = Git(), tmp_path / "pwned"
    workspace = await git.clone(str(origin), "main", "b", tmp_path / "ws")
    hooks = Path(workspace.git_dir) / "hooks"
    for hook in ("pre-commit", "commit-msg", "post-commit", "pre-push"):
        _plant(hooks / hook, marker)
    _git(tmp_path, "--git-dir", workspace.git_dir, "config", "core.hooksPath", str(hooks))
    _git(tmp_path, "--git-dir", workspace.git_dir, "config", "core.fsmonitor", str(hooks / "fs"))
    _plant(hooks / "fs", marker)

    (Path(workspace.path) / "new.txt").write_text("hello\n")
    assert "+hello" in await git.diff(workspace)
    assert await git.commit(workspace, "Add file")
    await git.push(workspace)
    assert not marker.exists(), marker.read_text()


async def test_tampered_dot_git_in_the_worktree_is_ignored(tmp_path, origin):
    git, marker = Git(), tmp_path / "pwned"
    workspace = await git.clone(str(origin), "main", "b", tmp_path / "ws")
    worktree = Path(workspace.path)
    (worktree / ".git").unlink()
    evil = worktree / ".git"
    _git(tmp_path, "init", "--quiet", str(evil.parent / "evil"))
    (worktree / "evil" / ".git").rename(evil)
    (worktree / "evil").rmdir()
    _plant(evil / "hooks" / "pre-commit", marker)
    for key in ("core.fsmonitor", "diff.external", "core.sshCommand"):
        _git(worktree, "--git-dir", str(evil), "config", key, _plant(tmp_path / key, marker))
    (worktree / "new.txt").write_text("hello\n")

    assert "+hello" in await git.diff(workspace)
    commit = await git.commit(workspace, "Add file")
    await git.push(workspace)

    assert not marker.exists(), marker.read_text()
    head = subprocess.run(
        ["git", "--git-dir", workspace.git_dir, "rev-parse", "HEAD"], capture_output=True, text=True
    )
    assert head.stdout.strip() == commit


async def test_nested_repository_config_does_not_run(tmp_path, origin):
    git, marker = Git(), tmp_path / "pwned"
    workspace = await git.clone(str(origin), "main", "b", tmp_path / "ws")
    nested = Path(workspace.path) / "vendor"
    _git(tmp_path, "init", "--quiet", str(nested))
    (nested / ".gitattributes").write_text("* filter=evil\n")
    (nested / "file.txt").write_text("one\n")
    _git(nested, "add", ".")
    _git(nested, "-c", "user.name=x", "-c", "user.email=x@x", "commit", "--quiet", "-m", "x")
    _git(nested, "config", "filter.evil.clean", _plant(tmp_path / "clean", marker))
    _git(nested, "config", "core.fsmonitor", _plant(tmp_path / "fs", marker))
    marker.unlink(missing_ok=True)
    (nested / "file.txt").write_text("two\n")

    with pytest.raises(GitError, match="nested git repositories: vendor"):
        await git.diff(workspace)
    with pytest.raises(GitError, match="nested git repositories: vendor"):
        await git.commit(workspace, "Add vendor")
    assert not marker.exists()


async def test_legacy_in_tree_git_directory_is_refused(tmp_path, origin):
    dest = tmp_path / "ws"
    _git(tmp_path, "clone", "--quiet", str(origin), str(dest))
    with pytest.raises(LegacyWorkspaceError, match="delete it"):
        await Git().clone(str(origin), "main", "b", dest)


async def test_git_env_pins_the_trusted_git_dir(tmp_path, origin):
    workspace = await Git().clone(str(origin), "main", "b", tmp_path / "ws")
    worktree = Path(workspace.path)
    (worktree / ".git").write_text(f"gitdir: {tmp_path / 'elsewhere'}\n")
    result = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"],
        cwd=worktree,
        env={**os.environ, **workspace.git_env},
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == workspace.git_dir
    assert workspace.git_env["GIT_CONFIG_KEY_0"] == "core.hooksPath"

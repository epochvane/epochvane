import subprocess
from pathlib import Path

from epochvane.resources.project import Repository
from epochvane.scm import Git, Workspace, pull_request_command


async def test_clone_diff_commit_push(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    assert workspace == await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")

    (Path(workspace.path) / "new.txt").write_text("hello\n")
    assert "+hello" in await git.diff(workspace)

    commit = await git.commit(workspace, "Add file")
    assert commit
    assert await git.commit(workspace, "Nothing") is None

    await git.push(workspace)
    branches = subprocess.run(
        ["git", "-C", origin, "branch", "--list", "epochvane/test"], capture_output=True, text=True
    )
    assert "epochvane/test" in branches.stdout


def test_pull_request_commands():
    workspace = Workspace(path="/w", branch="epochvane/x", base="abc")

    def command(provider: str) -> list[str] | None:
        repository = Repository(provider=provider, url="u", default_branch="main")
        return pull_request_command(repository, workspace, "t", "b", draft=True)

    assert command("GitHub")[:4] == ["gh", "pr", "create", "--draft"]
    assert command("GitLab")[:4] == ["glab", "mr", "create", "--draft"]
    assert command("Git") is None

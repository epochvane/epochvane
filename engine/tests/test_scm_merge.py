import subprocess
from pathlib import Path

import pytest

from epochvane.scm import CHECKPOINT_REF, Git, GitError


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _rev(git_dir: str, *args: str) -> str:
    return subprocess.run(
        ["git", "--git-dir", git_dir, "rev-parse", *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _parents(git_dir: str) -> list[str]:
    return subprocess.run(
        ["git", "--git-dir", git_dir, "rev-list", "--parents", "-n", "1", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()


def _commit_and_push(clone: Path, message: str) -> None:
    _git(clone, "add", "--all")
    _git(
        clone,
        "-c",
        "user.name=x",
        "-c",
        "user.email=x@localhost",
        "commit",
        "--quiet",
        "-m",
        message,
    )
    _git(clone, "push", "--quiet", "origin", "main")


def _advance_main(tmp_path, origin, name: str, filename: str, content: str) -> str:
    clone = tmp_path / name
    _git(tmp_path, "clone", "--quiet", str(origin), str(clone))
    (clone / filename).write_text(content)
    _commit_and_push(clone, "advance main")
    return _rev(str(origin), "main")


def _advance_main_slugify(tmp_path, origin, name: str, replacement: str) -> str:
    clone = tmp_path / name
    _git(tmp_path, "clone", "--quiet", str(origin), str(clone))
    path = clone / "src" / "slugify.js"
    path.write_text(path.read_text().replace("    .trim()", f"    {replacement}"))
    _commit_and_push(clone, "advance main")
    return _rev(str(origin), "main")


def _edit_branch_slugify(workspace, replacement: str) -> None:
    path = Path(workspace.path) / "src" / "slugify.js"
    path.write_text(path.read_text().replace("    .trim()", f"    {replacement}"))


async def _conflicting_workspace(git, origin, tmp_path):
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    _edit_branch_slugify(workspace, ".trimStart()")
    branch = await git.commit(workspace, "trim start")
    assert branch
    main_head = _advance_main_slugify(tmp_path, origin, "main-clone", ".trimEnd()")
    result = await git.merge_base(workspace, "main")
    return workspace, branch, main_head, result


async def test_clean_merge_has_two_parents(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    (Path(workspace.path) / "branch.txt").write_text("from branch\n")
    branch = await git.commit(workspace, "branch work")
    assert branch

    main_head = _advance_main(tmp_path, origin, "main-clone", "main.txt", "from main\n")
    result = await git.merge_base(workspace, "main")

    assert result.status == "merged"
    assert result.base == main_head
    assert result.files == ()
    assert await git.merging(workspace) is False
    parents = _parents(workspace.git_dir)
    assert len(parents) == 3
    assert parents[1] == branch
    assert parents[2] == main_head
    assert (Path(workspace.path) / "main.txt").read_text() == "from main\n"
    assert (Path(workspace.path) / "branch.txt").read_text() == "from branch\n"


async def test_unmoved_main_returns_current(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    (Path(workspace.path) / "branch.txt").write_text("from branch\n")
    branch = await git.commit(workspace, "branch work")
    assert branch

    result = await git.merge_base(workspace, "main")

    assert result.status == "current"
    assert result.base == workspace.base
    assert result.files == ()
    assert _rev(workspace.git_dir, "HEAD") == branch


async def test_conflicting_merge_stays_open(tmp_path, origin):
    git = Git()
    workspace, branch, main_head, result = await _conflicting_workspace(git, origin, tmp_path)

    assert result.status == "conflicts"
    assert result.base == main_head
    assert result.files == ("src/slugify.js",)
    assert await git.merging(workspace) is True
    assert await git.checkpoint(workspace, "during merge") is None
    with pytest.raises(GitError, match="still in progress"):
        await git.commit(workspace, "publish during merge")
    assert _rev(workspace.git_dir, "HEAD") == branch


async def test_commit_merge_rejects_markers_then_concludes(tmp_path, origin):
    git = Git()
    workspace, branch, main_head, result = await _conflicting_workspace(git, origin, tmp_path)
    assert result.status == "conflicts"

    remaining = await git.commit_merge(workspace, "main", result.files)
    assert remaining.status == "conflicts"
    assert remaining.base == main_head
    assert remaining.files == ("src/slugify.js",)
    assert await git.merging(workspace) is True
    assert _rev(workspace.git_dir, "HEAD") == branch

    (Path(workspace.path) / "src" / "slugify.js").write_text(
        "export function slugify(text) {\n"
        "  return text\n"
        "    .toLowerCase()\n"
        "    .trimStart()\n"
        "    .trimEnd()\n"
        '    .replace(/[^a-z0-9]+/g, "-")\n'
        '    .replace(/^-+|-+$/g, "");\n'
        "}\n"
    )
    done = await git.commit_merge(workspace, "main", result.files)
    assert done.status == "merged"
    assert done.base == main_head
    assert done.files == ()
    assert await git.merging(workspace) is False
    parents = _parents(workspace.git_dir)
    assert len(parents) == 3
    assert parents[1] == branch
    assert parents[2] == main_head


async def test_merge_is_idempotent_after_concluding(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    (Path(workspace.path) / "branch.txt").write_text("from branch\n")
    assert await git.commit(workspace, "branch work")
    main_head = _advance_main(tmp_path, origin, "main-clone", "main.txt", "from main\n")
    assert (await git.merge_base(workspace, "main")).status == "merged"
    head = _rev(workspace.git_dir, "HEAD")

    again = await git.merge_base(workspace, "main")
    assert again.status == "merged"
    assert again.base == main_head
    assert _rev(workspace.git_dir, "HEAD") == head

    repeated = await git.commit_merge(workspace, "main", ())
    assert repeated.status == "merged"
    assert repeated.base == main_head
    assert _rev(workspace.git_dir, "HEAD") == head


async def test_push_after_merge_on_pushed_branch(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    (Path(workspace.path) / "branch.txt").write_text("from branch\n")
    assert await git.commit(workspace, "branch work")
    await git.push(workspace)

    main_head = _advance_main(tmp_path, origin, "main-clone", "main.txt", "from main\n")
    assert (await git.merge_base(workspace, "main")).status == "merged"
    await git.push(workspace)

    subprocess.run(
        [
            "git",
            "--git-dir",
            str(origin),
            "merge-base",
            "--is-ancestor",
            "main",
            "epochvane/test",
        ],
        check=True,
        capture_output=True,
    )
    pushed = subprocess.run(
        [
            "git",
            "--git-dir",
            str(origin),
            "rev-list",
            "--parents",
            "-n",
            "1",
            "refs/heads/epochvane/test",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert len(pushed) == 3
    assert pushed[2] == main_head


async def test_checkpoint_merge_moves_ref_to_merge_commit(tmp_path, origin):
    git = Git()
    workspace = await git.clone(str(origin), "main", "epochvane/test", tmp_path / "ws")
    (Path(workspace.path) / "new.txt").write_text("one\n")
    first = await git.checkpoint(workspace, "task-01")
    assert first is not None
    await git.advance_to_checkpoint(workspace)
    assert _rev(workspace.git_dir, "HEAD") == first.commit

    main_head = _advance_main(tmp_path, origin, "main-clone", "main.txt", "from main\n")
    result = await git.merge_base(workspace, "main")
    assert result.status == "merged"
    assert result.base == main_head
    workspace = workspace.model_copy(update={"base": result.base})

    checkpoint = await git.checkpoint_merge(workspace)

    assert checkpoint is not None
    assert checkpoint.commit == _rev(workspace.git_dir, "HEAD")
    assert _rev(workspace.git_dir, CHECKPOINT_REF) == checkpoint.commit
    assert [(f.path, f.added, f.removed) for f in checkpoint.files] == [("new.txt", 1, 0)]

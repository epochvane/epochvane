from epochvane.orchestration.closing import closing_message
from epochvane.scm import FileChange


def change(path, added=1, removed=0):
    return FileChange(path=path, added=added, removed=removed)


def test_no_files():
    assert closing_message("Done.", (), "epochvane/x", "GitHub", True) == (
        "Done.\n\nNo files changed, so there is nothing to push."
    )


def test_no_files_and_empty_summary():
    assert closing_message("  ", (), "epochvane/x", "GitHub", False) == (
        "No files changed, so there is nothing to push."
    )


def test_one_file():
    assert closing_message(
        "Added a helper.", (change("a.py", 12, 3),), "epochvane/x", "GitHub", True
    ) == (
        "Added a helper.\n\n"
        "1 file changed (+12 -3) on branch `epochvane/x`: a.py. "
        "Nothing has been pushed; ask me to push the branch or open a "
        "pull request when you want it."
    )


def test_more_than_eight_files():
    files = tuple(change(f"{i}.py", 1, 0) for i in range(10))
    message = closing_message("Many files.", files, "epochvane/x", "GitHub", True)
    assert message == (
        "Many files.\n\n"
        "10 files changed (+10 -0) on branch `epochvane/x`: "
        "0.py, 1.py, 2.py, 3.py, 4.py, 5.py, 6.py, 7.py, and 2 more. "
        "Nothing has been pushed; ask me to push the branch or open a "
        "pull request when you want it."
    )
    assert "8.py" not in message
    assert "9.py" not in message


def test_gitlab_says_merge_request():
    message = closing_message("Done.", (change("a.py"),), "epochvane/x", "GitLab", True)
    assert "open a merge request" in message
    assert "pull request" not in message


def test_pull_request_false_asks_only_to_push():
    message = closing_message("Done.", (change("a.py"),), "epochvane/x", "GitLab", False)
    assert message.endswith("Nothing has been pushed; ask me to push the branch when you want it.")
    assert "merge request" not in message
    assert "pull request" not in message


def test_already_pushed_branch_says_new_changes_are_not_pushed():
    message = closing_message(
        "Done.", (change("a.py"),), "epochvane/x", "GitHub", True, already_pushed=True
    )
    assert message.endswith(
        "These new changes have not been pushed yet; the branch has already "
        "been pushed, so ask me to push them to update the branch or its open "
        "pull request when you want it."
    )
    assert "Nothing has been pushed" not in message


def test_already_pushed_branch_without_pull_request_asks_only_to_push():
    message = closing_message(
        "Done.", (change("a.py"),), "epochvane/x", "GitLab", False, already_pushed=True
    )
    assert message.endswith(
        "These new changes have not been pushed yet; the branch has already "
        "been pushed, so ask me to push them to update the branch when you want it."
    )
    assert "merge request" not in message
    assert "pull request" not in message


def test_binary_files_count_as_zero():
    message = closing_message(
        "Done.",
        (change("logo.png", None, None), change("a.py", 2, 1)),
        "epochvane/x",
        "GitHub",
        True,
    )
    assert "2 files changed (+2 -1)" in message

from epochvane.scm import FileChange


def closing_message(
    summary: str,
    files: tuple[FileChange, ...],
    branch: str,
    provider: str,
    pull_request: bool,
    already_pushed: bool = False,
) -> str:
    paragraphs = []
    summary = summary.strip()
    if summary:
        paragraphs.append(summary)
    if not files:
        paragraphs.append("No files changed, so there is nothing to push.")
        return "\n\n".join(paragraphs)
    added = sum(change.added or 0 for change in files)
    removed = sum(change.removed or 0 for change in files)
    noun = "file" if len(files) == 1 else "files"
    listed = ", ".join(change.path for change in files[:8])
    if len(files) > 8:
        listed += f", and {len(files) - 8} more"
    if already_pushed:
        if pull_request:
            kind = "merge request" if provider == "GitLab" else "pull request"
            closing = (
                "These new changes have not been pushed yet; the branch has already "
                f"been pushed, so ask me to push them to update the branch or its open "
                f"{kind} when you want it."
            )
        else:
            closing = (
                "These new changes have not been pushed yet; the branch has already "
                "been pushed, so ask me to push them to update the branch when you want it."
            )
    elif pull_request:
        kind = "merge request" if provider == "GitLab" else "pull request"
        closing = (
            f"Nothing has been pushed; ask me to push the branch or open a {kind} when you want it."
        )
    else:
        closing = "Nothing has been pushed; ask me to push the branch when you want it."
    header = f"{len(files)} {noun} changed (+{added} -{removed}) on branch `{branch}`: {listed}."
    paragraphs.append(f"{header} {closing}")
    return "\n\n".join(paragraphs)

import json
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from epochvane.resources.base import Model
from epochvane.resources.project import Repository
from epochvane.sandboxes import run_process

from .git import GitError
from .pull_requests import repository_location

type Checks = Literal["passing", "failing", "pending", "none", "unknown"]

_GITHUB_FIELDS = (
    "number,url,title,state,isDraft,isCrossRepository,mergeable,reviewDecision,mergedAt,mergeCommit"
)
_ROLLUP = "statusCheckRollup"
_PASSED = {"SUCCESS", "NEUTRAL", "SKIPPED"}
_WAITING = {"", "PENDING", "EXPECTED"}
_REVIEWS = {
    "APPROVED": "approved",
    "CHANGES_REQUESTED": "changes_requested",
    "REVIEW_REQUIRED": "required",
    "requested_changes": "changes_requested",
    "not_approved": "required",
}
_PIPELINES: dict[str, Checks] = {
    "success": "passing",
    "failed": "failing",
    "canceled": "failing",
    "skipped": "none",
}


class ChangeRequest(Model):
    number: int
    url: str
    title: str
    state: Literal["draft", "open", "merged", "closed"]
    checks: Checks
    """`unknown` when the credentials may not read check results."""
    conflicts: bool | None = None
    review: Literal["approved", "changes_requested", "required"] | None = None
    merged_at: str | None = None
    merge_commit: str | None = None


async def change_request_for(
    repository: Repository, branch: str, env: Mapping[str, str]
) -> ChangeRequest | None:
    """The newest change request from this branch in any state, however it was opened."""
    match repository.provider:
        case "GitHub":
            return await _github(repository, branch, env)
        case "GitLab":
            return await _gitlab(repository, branch, env)
        case _:
            return None


async def run_cli(command: Sequence[str], env: Mapping[str, str]) -> str:
    try:
        result = await run_process(command, env=env)
    except FileNotFoundError:
        raise GitError(f"{command[0]} is not installed or not on PATH") from None
    if not result.ok:
        raise GitError(f"{command[0]} failed: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout


async def _github(
    repository: Repository, branch: str, env: Mapping[str, str]
) -> ChangeRequest | None:
    host, path = repository_location(repository.url)
    command = ["gh", "pr", "list", "--repo", f"{host}/{path}", "--head", branch]
    command += ["--state", "all", "--limit", "10", "--json"]
    try:
        output = await run_cli([*command, f"{_GITHUB_FIELDS},{_ROLLUP}"], env)
    except GitError as error:
        if _ROLLUP not in str(error):
            raise
        # one unreadable field makes gh return nothing at all
        output = await run_cli([*command, _GITHUB_FIELDS], env)
    found = [item for item in json.loads(output) if not item["isCrossRepository"]]
    if not found:
        return None
    item = found[0]
    state = item["state"].lower()
    return ChangeRequest(
        number=item["number"],
        url=item["url"],
        title=item["title"],
        state="draft" if state == "open" and item["isDraft"] else state,
        checks=_rollup(item[_ROLLUP]) if _ROLLUP in item else "unknown",
        conflicts={"CONFLICTING": True, "MERGEABLE": False}.get(item["mergeable"]),
        review=_REVIEWS.get(item["reviewDecision"] or ""),
        merged_at=item["mergedAt"],
        merge_commit=(item["mergeCommit"] or {}).get("oid"),
    )


def _rollup(checks: list[dict[str, Any]] | None) -> Checks:
    if not checks:
        return "none"
    results = {
        check.get("conclusion") or "" if "conclusion" in check else check.get("state") or ""
        for check in checks
    }
    if results - _PASSED - _WAITING:
        return "failing"
    return "pending" if results & _WAITING else "passing"


async def _gitlab(
    repository: Repository, branch: str, env: Mapping[str, str]
) -> ChangeRequest | None:
    host, path = repository_location(repository.url)
    where = ("--repo", f"https://{host}/{path}", "-F", "json")
    listed = json.loads(
        await run_cli(("glab", "mr", "list", "--all", "--source-branch", branch, *where), env)
    )
    own = [m for m in listed if m.get("source_project_id") == m.get("target_project_id")]
    if not own:
        return None
    # only the single view carries the pipeline
    item = json.loads(await run_cli(("glab", "mr", "view", str(own[0]["iid"]), *where), env))
    state = {"opened": "open", "locked": "open"}.get(item["state"], item["state"])
    pipeline = item.get("head_pipeline")
    return ChangeRequest(
        number=item["iid"],
        url=item["web_url"],
        title=item["title"],
        state="draft" if state == "open" and item.get("draft") else state,
        checks=_PIPELINES.get(pipeline["status"], "pending") if pipeline else "none",
        conflicts=item.get("has_conflicts"),
        review=_REVIEWS.get(item.get("detailed_merge_status") or ""),
        merged_at=item.get("merged_at"),
        merge_commit=item.get("merge_commit_sha") or item.get("squash_commit_sha") or None,
    )

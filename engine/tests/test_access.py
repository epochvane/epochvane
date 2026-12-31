import json
import os
import subprocess
from pathlib import Path

import pytest
from temporalio.exceptions import ApplicationError

from epochvane.config import EnvSecretResolver
from epochvane.events import JsonlEventStore
from epochvane.orchestration import RunActivities
from epochvane.orchestration.contract import BranchCheck
from epochvane.resources.project import Repository
from epochvane.sandboxes import LocalSandboxProvider
from epochvane.scm import AccessError, access_env, change_request_for, check_access

TOKEN = "own-token-0123456789"
SECRETS = EnvSecretResolver({"SHOP_REPO_TOKEN": TOKEN})
GITHUB = Repository(
    provider="GitHub", url="https://github.com/acme/shop.git", credentials_ref="shop-repo"
)
GITLAB = Repository(
    provider="GitLab", url="git@gitlab.example.com:acme/shop.git", credentials_ref="shop-repo"
)
PULL = {
    "number": 7,
    "url": "https://github.com/acme/shop/pull/7",
    "title": "Add a basket",
    "state": "OPEN",
    "isDraft": False,
    "isCrossRepository": False,
    "mergeable": "MERGEABLE",
    "reviewDecision": "",
    "mergedAt": None,
    "mergeCommit": None,
    "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}, {"state": "SUCCESS"}],
}
MERGE = {
    "iid": 9,
    "web_url": "https://gitlab.example.com/acme/shop/-/merge_requests/9",
    "title": "Add a basket",
    "state": "opened",
    "draft": False,
    "has_conflicts": False,
    "detailed_merge_status": "mergeable",
    "merged_at": None,
    "merge_commit_sha": None,
    "source_project_id": 1,
    "target_project_id": 1,
    "head_pipeline": {"status": "running"},
}


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Puts a stand-in gh or glab first on PATH and returns what it was called with."""
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    for name in ("GH_TOKEN", "GITLAB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    calls = tmp_path / "calls"

    def install(name: str, script: str):
        path = folder / name
        path.write_text(f'#!/bin/sh\necho "$GH_TOKEN$GITLAB_TOKEN $*" >> {calls}\n{script}\n')
        path.chmod(0o755)
        return lambda: calls.read_text().splitlines()

    return install


def _reply(value: object) -> str:
    return f"cat <<'JSON'\n{json.dumps(value)}\nJSON"


def test_a_project_without_credentials_uses_the_machine_logins():
    repository = GITHUB.model_copy(update={"credentials_ref": None})
    assert access_env(repository, SECRETS) == {}


def test_a_missing_token_names_the_variable_to_set():
    with pytest.raises(AccessError, match="SHOP_REPO_TOKEN"):
        access_env(GITHUB, EnvSecretResolver({}))


@pytest.mark.parametrize(
    ("provider", "url", "variable"),
    [
        ("GitHub", "https://github.com/acme/shop", "GH_TOKEN"),
        ("GitHub", "https://acme.ghe.com/acme/shop", "GH_TOKEN"),
        ("GitHub", "https://git.acme.test/acme/shop", "GH_ENTERPRISE_TOKEN"),
        ("GitLab", "https://gitlab.com/acme/shop", "GITLAB_TOKEN"),
    ],
)
def test_the_provider_cli_gets_the_token(provider, url, variable):
    repository = Repository(provider=provider, url=url, credentials_ref="shop-repo")
    assert access_env(repository, SECRETS)[variable] == TOKEN


def _credential(host: str) -> subprocess.CompletedProcess[str]:
    env = access_env(GITHUB, SECRETS)
    assert not any(TOKEN in value for name, value in env.items() if name.startswith("GIT_"))
    return subprocess.run(
        ["git", "credential", "fill"],
        input=f"protocol=https\nhost={host}\n\n",
        env={"PATH": os.environ["PATH"], "HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", **env},
        capture_output=True,
        text=True,
    )


def test_git_gets_the_token_over_https_for_that_host_only():
    assert f"username=x-access-token\npassword={TOKEN}\n" in _credential("github.com").stdout
    other = _credential("elsewhere.test")
    assert other.returncode != 0
    assert TOKEN not in other.stdout


def test_an_ssh_repository_keeps_its_ssh_key():
    assert access_env(GITLAB, SECRETS) == {"GITLAB_TOKEN": TOKEN}


async def _status(repository: Repository):
    return await change_request_for(repository, "basket", access_env(repository, SECRETS))


async def test_github_status(cli):
    calls = cli("gh", _reply([PULL]))
    found = await _status(GITHUB)
    assert (found.number, found.state, found.checks, found.conflicts) == (
        7,
        "open",
        "passing",
        False,
    )
    assert calls()[0].startswith(
        f"{TOKEN} pr list --repo github.com/acme/shop --head basket --state all"
    )


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"isDraft": True}, {"state": "draft"}),
        ({"state": "CLOSED"}, {"state": "closed"}),
        (
            {"state": "MERGED", "mergedAt": "2026-01-02T03:04:05Z", "mergeCommit": {"oid": "abc"}},
            {"state": "merged", "merge_commit": "abc", "merged_at": "2026-01-02T03:04:05Z"},
        ),
        ({"mergeable": "CONFLICTING"}, {"conflicts": True}),
        ({"mergeable": "UNKNOWN"}, {"conflicts": None}),
        ({"reviewDecision": "CHANGES_REQUESTED"}, {"review": "changes_requested"}),
        ({"statusCheckRollup": []}, {"checks": "none"}),
        ({"statusCheckRollup": [{"status": "QUEUED", "conclusion": ""}]}, {"checks": "pending"}),
        ({"statusCheckRollup": [{"state": "PENDING"}]}, {"checks": "pending"}),
        (
            {"statusCheckRollup": [{"conclusion": ""}, {"conclusion": "FAILURE"}]},
            {"checks": "failing"},
        ),
    ],
)
async def test_github_states(cli, change, expected):
    cli("gh", _reply([PULL | change]))
    found = await _status(GITHUB)
    assert found.model_dump(include=set(expected)) == expected


async def test_github_status_without_permission_to_read_checks(cli):
    bare = {key: value for key, value in PULL.items() if key != "statusCheckRollup"}
    refuse = 'echo "Resource not accessible (nodes.0.statusCheckRollup)" >&2; exit 1'
    cli("gh", f'case "$*" in *statusCheckRollup*) {refuse};; esac\n{_reply([bare])}')
    found = await _status(GITHUB)
    assert (found.state, found.checks) == ("open", "unknown")


async def test_a_pull_request_from_a_fork_with_the_same_branch_name_is_not_ours(cli):
    cli("gh", _reply([PULL | {"isCrossRepository": True}]))
    assert await _status(GITHUB) is None


async def test_gitlab_status_reads_the_pipeline_from_the_single_view(cli):
    listed = {key: value for key, value in MERGE.items() if key != "head_pipeline"}
    calls = cli("glab", f'case "$2" in list) {_reply([listed])}\n;; view) {_reply(MERGE)}\n;; esac')
    found = await _status(GITLAB)
    assert (found.number, found.state, found.checks) == (9, "open", "pending")
    assert calls()[1].startswith(f"{TOKEN} mr view 9 --repo https://gitlab.example.com/acme/shop")


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"draft": True}, {"state": "draft"}),
        (
            {"state": "merged", "merge_commit_sha": "abc"},
            {"state": "merged", "merge_commit": "abc"},
        ),
        ({"state": "closed"}, {"state": "closed"}),
        ({"has_conflicts": True}, {"conflicts": True}),
        ({"detailed_merge_status": "not_approved"}, {"review": "required"}),
        ({"head_pipeline": None}, {"checks": "none"}),
        ({"head_pipeline": {"status": "success"}}, {"checks": "passing"}),
        ({"head_pipeline": {"status": "failed"}}, {"checks": "failing"}),
    ],
)
async def test_gitlab_states(cli, change, expected):
    item = MERGE | change
    cli("glab", f'case "$2" in list) {_reply([item])}\n;; view) {_reply(item)}\n;; esac')
    found = await _status(GITLAB)
    assert found.model_dump(include=set(expected)) == expected


async def test_no_change_request_yet(cli):
    cli("gh", "echo '[]'")
    cli("glab", "echo '[]'")
    assert await _status(GITHUB) is None
    assert await _status(GITLAB) is None


async def test_the_activity_reports_a_refusal_without_the_token(cli, tmp_path):
    cli("gh", 'echo "Could not resolve to a Repository; token: $GH_TOKEN" >&2; exit 1')
    activities = RunActivities(
        runtimes={},
        sandboxes=LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=JsonlEventStore(tmp_path / "events"),
        secrets=SECRETS,
    )
    with pytest.raises(ApplicationError, match="Could not resolve") as raised:
        await activities.change_request(BranchCheck(repository=GITHUB, branch="basket"))
    assert TOKEN not in str(raised.value)


async def _results(repository: Repository, secrets=SECRETS) -> dict[str, tuple[str, str]]:
    return {r.step: (r.status, r.fix) async for r in check_access(repository, secrets)}


async def test_check_access_on_a_plain_repository_pushes_nothing(origin):
    results = await _results(Repository(provider="Git", url=str(origin)))
    assert {step: status for step, (status, _) in results.items()} == {
        "credentials": "ok",
        "clone": "ok",
        "push": "ok",
    }
    branches = subprocess.run(
        ["git", "-C", origin, "branch", "--list"], capture_output=True, text=True
    )
    assert "access-check" not in branches.stdout


async def test_check_access_stops_at_a_missing_token():
    results = await _results(GITHUB, EnvSecretResolver({}))
    assert list(results) == ["credentials"]
    assert results["credentials"][0] == "failed"


async def test_check_access_reports_an_unreadable_repository(tmp_path):
    results = await _results(Repository(provider="Git", url=str(tmp_path / "missing.git")))
    assert results["clone"][0] == "failed"
    assert "read access" in results["clone"][1]


async def test_check_access_tells_the_project_token_from_the_machine_login(
    cli, origin, monkeypatch
):
    monkeypatch.setattr(
        "epochvane.scm.access_check.repository_location", lambda _: ("github.com", "acme/shop")
    )
    monkeypatch.setattr(
        "epochvane.scm.access.repository_location", lambda _: ("github.com", "acme/shop")
    )
    cli(
        "gh",
        'if [ -z "$GH_TOKEN" ]; then echo "Could not resolve to a Repository" >&2; exit 1; fi\n'
        'case "$1" in api) echo "403" >&2; exit 1;; esac',
    )
    repository = Repository(provider="GitHub", url=str(origin), credentials_ref="shop-repo")
    results = await _results(repository)
    assert results["pull requests"][0] == "ok"
    assert results["check results"][0] == "warning"
    assert results["machine login"][0] == "warning"
    assert "gh auth login" in results["machine login"][1]


async def test_check_access_says_when_the_cli_is_missing(origin, monkeypatch, tmp_path):
    git = Path(subprocess.check_output(["which", "git"], text=True).strip())
    (tmp_path / "only-git").mkdir()
    (tmp_path / "only-git" / "git").symlink_to(git)
    monkeypatch.setattr(
        "epochvane.scm.access_check.repository_location", lambda _: ("gitlab.com", "acme/shop")
    )
    monkeypatch.setenv("PATH", str(tmp_path / "only-git"))
    results = await _results(Repository(provider="GitLab", url=str(origin)))
    assert results["merge requests"][0] == "failed"

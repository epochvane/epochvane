from epochvane.config.secrets import SecretResolver, env_name
from epochvane.resources.base import SecretRef
from epochvane.resources.project import Repository

from .git import GitError
from .pull_requests import repository_location

_TOKEN = "EPOCHVANE_REPOSITORY_TOKEN"
_USERNAMES = {"GitHub": "x-access-token", "GitLab": "oauth2", "Git": "git"}


class AccessError(GitError):
    pass


def access_env(repository: Repository, secrets: SecretResolver) -> dict[str, str]:
    """The environment that gives git, gh and glab this repository's own token. Empty when the
    project names none: the worker's own logins and SSH keys are used."""
    if repository.credentials_ref is None:
        return {}
    ref = SecretRef(name=repository.credentials_ref.name, key="token")
    token = secrets.resolve(ref)
    if not token:
        raise AccessError(
            f"the repository's credentialsRef {ref.name!r} has no token: "
            f"set {env_name(ref)} in the worker's environment"
        )
    return {
        **_git_env(repository, token),
        **_cli_env(repository, token),
    }


def _git_env(repository: Repository, token: str) -> dict[str, str]:
    if not repository.url.startswith("https://"):
        return {}
    host = repository.url.removeprefix("https://").split("/", 1)[0].rsplit("@", 1)[-1]
    key = f"credential.https://{host}.helper"
    helper = (
        f'!f() {{ test "$1" = get && echo username={_USERNAMES[repository.provider]} '
        f'&& echo "password=${_TOKEN}"; }}; f'
    )
    return {
        _TOKEN: token,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": key,
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": key,
        "GIT_CONFIG_VALUE_1": helper,
    }


def _cli_env(repository: Repository, token: str) -> dict[str, str]:
    match repository.provider:
        case "GitHub":
            host, _ = repository_location(repository.url)
            cloud = host == "github.com" or host.endswith(".ghe.com")
            return {"GH_TOKEN" if cloud else "GH_ENTERPRISE_TOKEN": token}
        case "GitLab":
            return {"GITLAB_TOKEN": token}
        case _:
            return {}

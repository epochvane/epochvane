import os
from collections.abc import Mapping
from typing import Protocol

from epochvane.resources.base import SecretRef


class SecretResolver(Protocol):
    def resolve(self, ref: SecretRef) -> str | None: ...


class EnvSecretResolver:
    def __init__(self, environ: Mapping[str, str] = os.environ) -> None:
        self._environ = environ

    def resolve(self, ref: SecretRef) -> str | None:
        return self._environ.get(env_name(ref))


def env_name(ref: SecretRef) -> str:
    return f"{ref.name}_{ref.key or 'value'}".upper().replace("-", "_").replace(".", "_")

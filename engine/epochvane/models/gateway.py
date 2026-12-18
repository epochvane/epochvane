from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from epochvane.resources.models import ModelProviderSpec


@dataclass(frozen=True)
class ModelLease:
    base_url: str
    token: str

    def __repr__(self) -> str:
        return f"ModelLease(base_url={self.base_url!r})"


class ModelGateway(Protocol):
    def lease(
        self, run: str, provider_name: str, provider: ModelProviderSpec
    ) -> AbstractAsyncContextManager[ModelLease]: ...

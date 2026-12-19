import time
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Protocol

from epochvane.resources.models import ModelProviderSpec


class Traffic:
    def __init__(self) -> None:
        self.last: float | None = None
        self.in_flight = 0

    def touch(self) -> None:
        self.last = time.monotonic()

    def opened(self) -> None:
        self.in_flight += 1
        self.touch()

    def closed(self) -> None:
        self.in_flight -= 1
        self.touch()


@dataclass(frozen=True)
class ModelLease:
    base_url: str
    token: str
    traffic: Traffic = field(default_factory=Traffic, compare=False)

    def __repr__(self) -> str:
        return f"ModelLease(base_url={self.base_url!r})"


class ModelGateway(Protocol):
    def lease(
        self, run: str, provider_name: str, provider: ModelProviderSpec
    ) -> AbstractAsyncContextManager[ModelLease]: ...

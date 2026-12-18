from typing import Protocol

from .store import ResourceStore


class ConfigurationProvider(Protocol):
    def load(self) -> ResourceStore: ...

import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path

import yaml
from pydantic import ValidationError

from epochvane.resources import Resource, parse_resource

from .store import ResourceStore

_SUFFIXES = {".yaml", ".yml"}
_VARIABLE = re.compile(r"\$\{(\w+)(?::-([^}]*))?\}")


class ConfigurationError(ValueError):
    pass


class YamlConfigurationProvider:
    def __init__(self, *paths: Path, environ: Mapping[str, str] = os.environ) -> None:
        self._paths = paths
        self._environ = environ

    def load(self) -> ResourceStore:
        return ResourceStore(self._resources())

    def _resources(self) -> Iterator[Resource]:
        for file in self._files():
            text = self._interpolate(file, file.read_text())
            for index, document in enumerate(yaml.safe_load_all(text)):
                if document is None:
                    continue
                try:
                    yield parse_resource(document)
                except ValidationError as error:
                    raise ConfigurationError(f"{file}[{index}]: {error}") from error

    def _interpolate(self, file: Path, text: str) -> str:
        def substitute(match: re.Match[str]) -> str:
            name, default = match.groups()
            value = self._environ.get(name, default)
            if value is None:
                raise ConfigurationError(f"{file}: environment variable {name} is not set")
            return value

        return _VARIABLE.sub(substitute, text)

    def _files(self) -> Iterator[Path]:
        for path in self._paths:
            if path.is_dir():
                yield from sorted(p for p in path.rglob("*") if p.suffix in _SUFFIXES)
            else:
                yield path

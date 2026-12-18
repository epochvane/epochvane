import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Protocol

from .model import RunEvent
from .redaction import Redactor


class EventSink(Protocol):
    async def emit(self, event: RunEvent) -> None: ...


class JsonlEventStore:
    def __init__(
        self, root: Path, poll_interval: float = 0.5, redactor: Redactor | None = None
    ) -> None:
        self._root = root
        self._poll = poll_interval
        self._redactor = redactor or Redactor()
        self._locks: dict[str, asyncio.Lock] = {}

    async def emit(self, event: RunEvent) -> None:
        async with self._locks.setdefault(event.run, asyncio.Lock()):
            path = self._path(event.run)
            path.parent.mkdir(parents=True, exist_ok=True)
            stored = event.model_copy(
                update={
                    "seq": len(self._lines(path)) + 1,
                    "message": self._redactor.text(event.message),
                    "data": self._redactor.data(event.data),
                }
            )
            with path.open("a") as file:
                file.write(stored.model_dump_json() + "\n")

    def read(self, run: str, after: int = 0) -> list[RunEvent]:
        lines = self._lines(self._path(run))[after:]
        return [RunEvent.model_validate_json(line) for line in lines]

    async def follow(self, run: str, after: int = 0) -> AsyncIterator[RunEvent]:
        while True:
            for event in self.read(run, after):
                after = event.seq
                yield event
            await asyncio.sleep(self._poll)

    def _path(self, run: str) -> Path:
        return self._root / f"{run}.jsonl"

    @staticmethod
    def _lines(path: Path) -> list[str]:
        return path.read_text().splitlines() if path.exists() else []

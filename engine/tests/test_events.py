import asyncio
from datetime import UTC, datetime

from epochvane.events import JsonlEventStore, RunEvent


def event(message: str) -> RunEvent:
    return RunEvent(run="r1", at=datetime.now(UTC), kind="phase", message=message)


async def test_emit_assigns_sequence_and_reads_after(tmp_path):
    store = JsonlEventStore(tmp_path)
    await asyncio.gather(*(store.emit(event(str(i))) for i in range(5)))

    assert [e.seq for e in store.read("r1")] == [1, 2, 3, 4, 5]
    assert [e.seq for e in store.read("r1", after=3)] == [4, 5]
    assert store.read("absent") == []


async def test_follow_yields_new_events(tmp_path):
    store = JsonlEventStore(tmp_path, poll_interval=0.01)
    await store.emit(event("a"))
    stream = store.follow("r1")

    assert (await anext(stream)).message == "a"
    await store.emit(event("b"))
    assert (await asyncio.wait_for(anext(stream), 1)).message == "b"

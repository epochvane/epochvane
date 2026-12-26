import asyncio

import pytest

from epochvane.runtimes import Looping, ProgressWatchdog, unless_looping
from epochvane.runtimes.contract import AgentActivity


def bash(command: str, output: str = "", exit_code: int = 1) -> AgentActivity:
    return AgentActivity(
        kind="tool",
        message=command,
        data={"tool": "bash", "command": command, "output": output, "exitCode": exit_code},
    )


def write(path: str) -> AgentActivity:
    return AgentActivity(kind="tool", message=path, data={"tool": "write", "path": path})


def pytest_output(*names: str) -> str:
    return "\n".join(f"FAILED tests/test_x.py::{name}" for name in names)


def test_same_failing_pytest_run_trips() -> None:
    watchdog = ProgressWatchdog(3, 10)
    for _ in range(3):
        watchdog.observe(bash("pytest -q", pytest_output("test_a"), 1))
    assert watchdog.tripped.is_set()
    assert "pytest -q" in watchdog.evidence
    assert "test_a" in watchdog.evidence


def test_varying_command_same_failures_trips() -> None:
    watchdog = ProgressWatchdog(3, 10)
    for command in ("pytest -q", "pytest -x | tail -5", "pytest -q"):
        watchdog.observe(bash(command, pytest_output("test_a"), 1))
    assert watchdog.tripped.is_set()


def test_shrinking_failures_never_trip() -> None:
    watchdog = ProgressWatchdog(3, 10)
    for names in (("a", "b", "c"), ("a", "b"), ("a",)):
        watchdog.observe(bash("pytest -q", pytest_output(*names), 1))
    assert not watchdog.tripped.is_set()


def test_new_passing_test_each_time_does_not_trip() -> None:
    watchdog = ProgressWatchdog(3, 10)
    for passing in ("test_p1", "test_p2", "test_p3", "test_p4"):
        output = pytest_output("test_a") + f"\ntests/test_x.py::{passing} PASSED"
        watchdog.observe(bash("pytest -q", output, 1))
    assert not watchdog.tripped.is_set()


def test_identical_compile_errors_trip_and_changing_do_not() -> None:
    output = "src/x.c:1: error: boom 0x1234 at 12:34:56 (12ms)"
    watchdog = ProgressWatchdog(2, 10)
    watchdog.observe(bash("make check", output, 2))
    watchdog.observe(bash("make check", output, 2))
    assert watchdog.tripped.is_set()

    changing = ProgressWatchdog(2, 10)
    changing.observe(bash("make check", output, 2))
    changing.observe(bash("make check", "src/x.c:2: error: other 0x9999 at 01:02:03 (3ms)", 2))
    changing.observe(bash("make check", "src/x.c:3: error: third", 2))
    assert not changing.tripped.is_set()


def test_scratch_writes_count_once_per_path() -> None:
    watchdog = ProgressWatchdog(10, 2, roots=("/repo",))
    watchdog.observe(write("/tmp/debug.py"))
    watchdog.observe(write("/tmp/debug.py"))
    watchdog.observe(bash("echo hi > /tmp/debug.py", "", 0))
    assert not watchdog.tripped.is_set()
    watchdog.observe(bash("echo hi >> /tmp/other.py", "", 0))
    assert watchdog.tripped.is_set()
    assert "/tmp/debug.py" in watchdog.evidence
    assert "/tmp/other.py" in watchdog.evidence


def test_scratch_under_root_and_relative_do_not_count() -> None:
    watchdog = ProgressWatchdog(10, 1, roots=("/repo",))
    watchdog.observe(write("/repo/debug.py"))
    watchdog.observe(write("debug.py"))
    watchdog.observe(bash("echo hi > relative.txt && tee /repo/x.log", "", 0))
    assert not watchdog.tripped.is_set()
    watchdog.observe(bash("echo hi | tee -a /tmp/log.txt", "", 0))
    assert watchdog.tripped.is_set()


def test_cat_pytest_ini_is_ignored() -> None:
    watchdog = ProgressWatchdog(1, 10)
    watchdog.observe(bash("cat pytest.ini", pytest_output("test_a"), 1))
    watchdog.observe(bash("grep pytest x", pytest_output("test_a"), 1))
    assert not watchdog.tripped.is_set()


def test_non_tool_events_ignored() -> None:
    watchdog = ProgressWatchdog(1, 1)
    watchdog.observe(
        AgentActivity(kind="text", message="pytest", data={"tool": "bash", "command": "pytest"})
    )
    assert not watchdog.tripped.is_set()


async def test_unless_looping_returns_reply() -> None:
    async def call() -> str:
        return "ok"

    assert await unless_looping(call(), ProgressWatchdog(3, 10)) == "ok"


async def test_unless_looping_trips_and_cancels() -> None:
    watchdog = ProgressWatchdog(1, 10)
    cancelled = False

    async def call() -> str:
        nonlocal cancelled
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled = True
            raise
        return "never"

    watchdog.observe(bash("pytest -q", pytest_output("test_a"), 1))
    with pytest.raises(Looping):
        await unless_looping(call(), watchdog)
    assert cancelled

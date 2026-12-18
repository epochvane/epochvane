import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path

from .provider import ExecResult

TIMEOUT_EXIT_CODE = 124

LineHandler = Callable[[str], Awaitable[None]]


async def run_process(
    argv: Sequence[str],
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: timedelta | None = None,
    on_line: LineHandler | None = None,
) -> ExecResult:
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env={**os.environ, **(env or {})},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=16 * 1024 * 1024,
    )
    collect = asyncio.gather(_lines(process.stdout, on_line), _lines(process.stderr, None))
    try:
        stdout, stderr = await asyncio.wait_for(
            collect, timeout.total_seconds() if timeout else None
        )
    except TimeoutError:
        await _kill(process)
        return ExecResult(exit_code=TIMEOUT_EXIT_CODE, stdout="", stderr="timed out")
    except asyncio.CancelledError:
        await _kill(process)
        raise
    return ExecResult(exit_code=await process.wait(), stdout=stdout, stderr=stderr)


async def _kill(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        process.kill()
    await process.wait()


async def _lines(stream: asyncio.StreamReader | None, on_line: LineHandler | None) -> str:
    assert stream is not None
    chunks = []
    async for raw in stream:
        line = raw.decode(errors="replace")
        chunks.append(line)
        if on_line:
            await on_line(line.rstrip("\n"))
    return "".join(chunks)

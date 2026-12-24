import asyncio
import re
import shlex
from collections.abc import Awaitable
from contextlib import suppress

from .contract import AgentActivity

_DIRECT = {"pytest", "unittest", "tox", "jest", "vitest", "mocha", "rspec", "phpunit", "ctest"}
_SECOND = {
    "go",
    "cargo",
    "npm",
    "pnpm",
    "yarn",
    "bun",
    "deno",
    "dotnet",
    "mvn",
    "gradle",
    "gradlew",
    "make",
    "swift",
    "mix",
}
_DURATION = re.compile(r"\s*\(\d+(?:\.\d+)?(?:ms|s)\)\s*$")
_FAIL_PATTERNS = [
    re.compile(r"^(?:FAILED|ERROR)\s+(\S+)", re.M),
    re.compile(r"^(\S*::\S+)\s+FAILED\b", re.M),
    re.compile(r"^--- FAIL:\s*(.+)$", re.M),
    re.compile(r"^not ok\s+\d+\s+-\s*(.+)$", re.M),
    re.compile(r"^[\u2715\u2716\u2717\u00d7]\s*(.+)$", re.M),
    re.compile(r"^test\s+(.+?)\s+\.\.\.\s+FAILED\b", re.M),
    re.compile(r"^(?:FAIL|ERROR):\s*(.+)$", re.M),
]
_PASS_PATTERNS = [
    re.compile(r"^(\S*::\S+)\s+PASSED\b", re.M),
    re.compile(r"^--- PASS:\s*(.+)$", re.M),
    re.compile(r"^ok\s+\d+\s+-\s*(.+)$", re.M),
    re.compile(r"^[✓✔]\s*(.+)$", re.M),
    re.compile(r"^test\s+(.+?)\s+\.\.\.\s*ok\b", re.M),
]
_SEGMENT = re.compile(r"&&|\|\||[;|\n]")
_REDIRECT = re.compile(r"(?:\d*)>>?\s*([^\s;|&]+)")


class Looping(Exception):
    def __init__(self, evidence: str) -> None:
        super().__init__(evidence)
        self.evidence = evidence


def _basename(token: str) -> str:
    return token.rstrip("/").rsplit("/", 1)[-1]


def _is_var(token: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", token, re.S))


def _is_python(token: str) -> bool:
    return bool(re.fullmatch(r"python(\d+(?:\.\d+)*)?", _basename(token)))


def _segments(command: str) -> list[str]:
    return [part.strip() for part in _SEGMENT.split(command) if part.strip()]


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def _is_test_segment(tokens: list[str]) -> bool:
    i = 0
    while i < len(tokens):
        token = tokens[i]
        base = _basename(token)
        if _is_var(token) or token.startswith("-"):
            i += 1
            continue
        if base == "npx":
            i += 1
            while i < len(tokens) and tokens[i].startswith("-"):
                i += 1
            continue
        if base in ("uv", "poetry") and i + 1 < len(tokens) and tokens[i + 1] == "run":
            i += 2
            continue
        if (
            base == "timeout"
            and i + 1 < len(tokens)
            and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", tokens[i + 1])
        ):
            i += 2
            continue
        if _is_python(token) and i + 1 < len(tokens) and tokens[i + 1] == "-m":
            return i + 2 < len(tokens) and _basename(tokens[i + 2]) in _DIRECT
        break
    if i >= len(tokens):
        return False
    base = _basename(tokens[i])
    if base in _DIRECT:
        return True
    if base in _SECOND:
        rest = tokens[i + 1 :]
        if rest and rest[0] == "run":
            rest = rest[1:]
        return bool(rest and rest[0] in ("test", "check"))
    return base == "node" and "--test" in tokens


def _clean(name: str) -> str:
    return _DURATION.sub("", name.strip()).strip()


def _extract(patterns: list[re.Pattern[str]], output: str) -> set[str]:
    names: set[str] = set()
    for pattern in patterns:
        for match in pattern.finditer(output):
            name = _clean(match.group(1))
            if name:
                names.add(name)
    return names


def _pass_count(output: str) -> int:
    counts = [
        int(value)
        for pattern in (r"(\d+)\s+passed\b", r"# pass\s+(\d+)", r"\u2139 pass\s+(\d+)")
        for value in re.findall(pattern, output)
    ]
    return max(counts, default=0)


def _normalize_line(line: str) -> str:
    line = re.sub(r"0[xX][0-9a-fA-F]+", "#", line)
    line = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?\b", "#", line)
    return re.sub(r"\b\d+(?:\.\d+)?(?:ms|µs|us|ns|s|m|h)\b", "#", line)


def _failing_set(output: str, exit_code: object) -> frozenset[str]:
    names = _extract(_FAIL_PATTERNS, output)
    if names:
        return frozenset(names)
    if not isinstance(exit_code, int) or isinstance(exit_code, bool) or exit_code == 0:
        return frozenset()
    lines = [_normalize_line(line.strip()) for line in output.splitlines() if line.strip()]
    return frozenset(lines[-20:])


def _under(path: str, root: str) -> bool:
    root = root.rstrip("/")
    if root == "":
        return path.startswith("/")
    return path == root or path.startswith(root + "/")


def _clean_path(raw: str) -> str:
    return raw.strip().strip("'\"").rstrip(";|&")


def _scratch_from_shell(command: str) -> list[str]:
    paths = [_clean_path(match.group(1)) for match in _REDIRECT.finditer(command)]
    for segment in _segments(command):
        tokens = _tokens(segment)
        for index, token in enumerate(tokens):
            if token != "tee":
                continue
            rest = tokens[index + 1 :]
            while rest and rest[0] in ("-a", "--"):
                rest = rest[1:]
            if rest:
                paths.append(_clean_path(rest[0]))
    return paths


class ProgressWatchdog:
    def __init__(
        self,
        max_test_runs: int,
        max_scratch_files: int,
        test_commands: tuple[str, ...] = (),
        roots: tuple[str, ...] = (),
    ) -> None:
        self.max_test_runs = max_test_runs
        self.max_scratch_files = max_scratch_files
        self.test_commands = test_commands
        self.roots = roots
        self.tripped: asyncio.Event = asyncio.Event()
        self.evidence: str = ""
        self._seen_passing: set[str] = set()
        self._seen_failing: set[frozenset[str]] = set()
        self._failed_commands: set[str] = set()
        self._max_pass_count = 0
        self._stale: list[tuple[str, frozenset[str]]] = []
        self._scratch: list[str] = []

    def observe(self, item: AgentActivity) -> None:
        if self.tripped.is_set() or item.kind != "tool":
            return
        tool = item.data.get("tool")
        if tool == "bash":
            command = item.data.get("command")
            if isinstance(command, str) and command:
                self._observe_shell(command, item.data.get("output"), item.data.get("exitCode"))
        elif tool == "write":
            path = item.data.get("path")
            if isinstance(path, str):
                self._observe_scratch(path)

    def _observe_shell(self, command: str, output: object, exit_code: object) -> None:
        for path in _scratch_from_shell(command):
            self._observe_scratch(path)
            if self.tripped.is_set():
                return
        if self._is_test_run(command):
            self._observe_test(command, output if isinstance(output, str) else "", exit_code)

    def _is_test_run(self, command: str) -> bool:
        if any(cmd.strip() and cmd.strip() in command for cmd in self.test_commands):
            return True
        return any(_is_test_segment(_tokens(segment)) for segment in _segments(command))

    def _observe_test(self, command: str, output: str, exit_code: object) -> None:
        failing = _failing_set(output, exit_code)
        passing = _extract(_PASS_PATTERNS, output)
        count = _pass_count(output)
        fresh = bool(passing - self._seen_passing) or count > self._max_pass_count
        self._seen_passing.update(passing)
        self._max_pass_count = max(self._max_pass_count, count)
        if not failing:
            if fresh or command in self._failed_commands:
                self._progress()
            return
        self._failed_commands.add(command)
        if fresh or failing not in self._seen_failing:
            self._progress()
        self._seen_failing.add(failing)
        self._stale.append((command, failing))
        if len(self._stale) >= self.max_test_runs:
            self._trip_tests()

    def _progress(self) -> None:
        self._stale.clear()
        self._scratch.clear()

    def _observe_scratch(self, path: str) -> None:
        if not path.startswith("/") or path in self._scratch:
            return
        if (
            any(_under(path, root) for root in self.roots)
            or _under(path, "/dev")
            or _under(path, "/proc")
        ):
            return
        self._scratch.append(path)
        if len(self._scratch) >= self.max_scratch_files:
            lines = [
                f"{len(self._scratch)} scratch files were written outside the repository "
                "without progress.",
                *self._scratch,
            ]
            self._trip("\n".join(lines))

    def _trip_tests(self) -> None:
        counts: dict[str, int] = {}
        for command, _ in self._stale:
            counts[command] = counts.get(command, 0) + 1
        lines = [f"{len(self._stale)} test runs made no progress."]
        lines.extend(f"{count}x {command[:200]}" for command, count in list(counts.items())[:10])
        lines.append("Still failing:")
        names: list[str] = []
        for _, failing in self._stale:
            for name in failing:
                if name not in names:
                    names.append(name)
        lines.extend(name[:200] for name in names[:20])
        self._trip("\n".join(lines))

    def _trip(self, evidence: str) -> None:
        if self.tripped.is_set():
            return
        self.evidence = evidence[:3000]
        self.tripped.set()


async def unless_looping[T](call: Awaitable[T], watchdog: ProgressWatchdog) -> T:
    task = asyncio.ensure_future(call)
    waiter = asyncio.ensure_future(watchdog.tripped.wait())
    try:
        done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            return await task
        raise Looping(watchdog.evidence)
    finally:
        waiter.cancel()
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
        with suppress(asyncio.CancelledError, Exception):
            await waiter

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "standalone"
SEED = ROOT / "examples" / "seed-demo-repo.sh"


@pytest.fixture(autouse=True)
def plain_terminal(monkeypatch):
    for name in ("GITHUB_ACTIONS", "FORCE_COLOR", "TTY_COMPATIBLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setenv("COLUMNS", "200")


@pytest.fixture
def examples_dir() -> Path:
    return EXAMPLES


@pytest.fixture
def origin(tmp_path) -> Path:
    path = tmp_path / "origin.git"
    subprocess.run([SEED, path], check=True, capture_output=True)
    return path


@pytest.fixture
def config_dir(tmp_path, origin) -> Path:
    target = tmp_path / "config"
    target.mkdir()
    for source in EXAMPLES.glob("*.yaml"):
        text = source.read_text().replace("/tmp/epochvane-demo.git", str(origin))
        # most workflow tests exercise the plan gate, so the fixture keeps it; tests without
        # it pass approvals={"plan": "NotRequired"}
        text = text.replace("plan: NotRequired", "plan: Required")
        (target / source.name).write_text(text)
    return target

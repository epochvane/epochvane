import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "examples" / "standalone"
SEED = ROOT / "examples" / "seed-demo-repo.sh"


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
        (target / source.name).write_text(text)
    return target

import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = ROOT / "engine" / "pyproject.toml"
PLUGIN = ROOT / "integrations" / "paseo" / "package.json"
CHANGELOG = ROOT / "CHANGELOG.md"
UNRELEASED = "## [Unreleased]"
VERSION_LINE = re.compile(r'^version = "(\d+)\.(\d+)\.(\d+)"$', re.MULTILINE)
PARTS = ("major", "minor", "patch")


def current() -> tuple[int, int, int]:
    match = VERSION_LINE.search(PYPROJECT.read_text())
    if not match:
        sys.exit(f"no version in {PYPROJECT}")
    major, minor, patch = (int(group) for group in match.groups())
    return major, minor, patch


def bumped(version: tuple[int, int, int], part: str) -> str:
    major, minor, patch = version
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def section(text: str, heading: str) -> str:
    start = text.index(heading) + len(heading)
    following = text.find("\n## ", start)
    return text[start : following if following >= 0 else len(text)].strip()


def bump(part: str) -> str:
    changelog = CHANGELOG.read_text()
    if not section(changelog, UNRELEASED):
        sys.exit("CHANGELOG.md has nothing under [Unreleased]")
    version = bumped(current(), part)

    PYPROJECT.write_text(VERSION_LINE.sub(f'version = "{version}"', PYPROJECT.read_text(), 1))
    package = json.loads(PLUGIN.read_text())
    package["version"] = version
    PLUGIN.write_text(json.dumps(package, indent=2) + "\n")
    heading = f"{UNRELEASED}\n\n## [{version}] - {date.today().isoformat()}"
    CHANGELOG.write_text(changelog.replace(UNRELEASED, heading, 1))
    return version


def notes(version: str) -> str:
    text = CHANGELOG.read_text()
    match = re.search(rf"^## \[{re.escape(version)}\][^\n]*$", text, re.MULTILINE)
    if not match:
        sys.exit(f"no CHANGELOG.md entry for {version}")
    return section(text, match.group(0))


def main(args: list[str]) -> None:
    match args:
        case ["version"]:
            print(".".join(map(str, current())))
        case ["bump", part] if part in PARTS:
            print(bump(part))
        case ["notes", version]:
            print(notes(version.removeprefix("v")))
        case _:
            sys.exit("usage: release.py version | bump major|minor|patch | notes VERSION")


if __name__ == "__main__":
    main(sys.argv[1:])

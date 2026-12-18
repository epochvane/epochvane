import json

from typer.testing import CliRunner

from epochvane.cli.main import app

runner = CliRunner()


def test_validate_counts_kinds(examples_dir):
    result = runner.invoke(app, ["validate", str(examples_dir / "epochvane.yaml")])
    assert result.exit_code == 0, result.output
    assert "AgentModel: 2" in result.output
    assert "ToolAccessPolicy: 1" in result.output


def test_resolve_mints_uid_and_prints_snapshot(examples_dir):
    result = runner.invoke(
        app,
        [
            "resolve",
            str(examples_dir / "slugify-truncate.yaml"),
            "--config",
            str(examples_dir / "epochvane.yaml"),
        ],
    )
    assert result.exit_code == 0, result.output
    snapshot = json.loads(result.output)
    assert snapshot["uid"]
    assert snapshot["profileName"] == "private-development"

import json
from pathlib import Path

from epochvane.agents import Validation
from epochvane.config import EnvSecretResolver, YamlConfigurationProvider
from epochvane.events import JsonlEventStore
from epochvane.models import ModelProxy
from epochvane.orchestration import RunActivities
from epochvane.orchestration.contract import ReviewInput
from epochvane.resolution import RunResolver
from epochvane.resources import AgentRun
from epochvane.runtimes import AgentReply, AgentRequest, AgentUsage, ScriptedRuntime, Shell
from epochvane.sandboxes import LocalSandboxProvider, Sandbox


class _ReviewRuntime(ScriptedRuntime):
    def __init__(self):
        self.prompts = []

    async def run(self, request: AgentRequest, sandbox: Sandbox, shell: Shell) -> AgentReply:
        self.prompts.append(request.prompt)
        return AgentReply(
            text=json.dumps(
                {
                    "approved": False,
                    "summary": "Fix x.",
                    "issues": ["x"],
                    "repeats": ["x"],
                }
            ),
            usage=AgentUsage(input=7, output=2),
        )


async def _prepared(config_dir, origin, tmp_path, runtime):
    run = AgentRun(
        metadata={"name": "r", "namespace": "epochvane", "uid": "u-1"},
        spec={"projectRef": "platform-ops", "objective": "Write a report"},
    )
    snapshot = RunResolver(YamlConfigurationProvider(config_dir).load()).resolve(run)
    events = JsonlEventStore(tmp_path / "events")
    activities = RunActivities(
        runtimes={"scripted": runtime},
        sandboxes=LocalSandboxProvider(),
        workspaces=tmp_path / "workspaces",
        events=events,
        gateway=ModelProxy(EnvSecretResolver({}), "http://proxy"),
    )
    workspace = await activities.prepare_workspace(snapshot)
    Path(workspace.path, "hello.txt").write_text("hello\n")
    return snapshot, activities, events, workspace


async def test_review_records_previous_and_repeats(config_dir, origin, tmp_path):
    runtime = _ReviewRuntime()
    snapshot, activities, events, workspace = await _prepared(config_dir, origin, tmp_path, runtime)
    validation = Validation(passed=True, report="ok")

    first = await activities.review(
        ReviewInput(snapshot=snapshot, workspace=workspace, validation=validation)
    )

    assert first.repeats == ()
    assert first.commit

    Path(workspace.path, "second.txt").write_text("second\n")
    second = await activities.review(
        ReviewInput(snapshot=snapshot, workspace=workspace, validation=validation, previous=first)
    )

    assert second.repeats == ("x",)
    assert second.commit
    section = runtime.prompts[-1].split("Issues from the previous review", 1)[1]
    assert "second.txt" in section

    stored = [event for event in events.read(snapshot.uid) if event.kind == "review"]
    assert stored[0].data == {"issues": ["x"], "repeats": []}
    assert stored[-1].data == {"issues": ["x"], "repeats": ["x"]}

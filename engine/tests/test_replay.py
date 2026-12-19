from pathlib import Path

import pytest
from temporalio.client import WorkflowHistory
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.worker import Replayer

from epochvane.orchestration import AgentRunWorkflow
from epochvane.orchestration.worker import _RUNNER

HISTORIES = Path(__file__).parent / "histories"


@pytest.mark.parametrize("name", ["completed", "failed_plan"])
async def test_histories_from_before_failure_gates_still_replay(name):
    history = WorkflowHistory.from_json(name, (HISTORIES / f"{name}.json").read_text())
    replayer = Replayer(
        workflows=[AgentRunWorkflow],
        workflow_runner=_RUNNER,
        data_converter=pydantic_data_converter,
    )
    result = await replayer.replay_workflow(history, raise_on_replay_failure=False)
    assert result.replay_failure is None

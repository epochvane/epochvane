from types import SimpleNamespace

from epochvane.orchestration.client import _parent_base_commit


class FakeHandle:
    def __init__(self, result=None, result_error=None, status=None):
        self._result = result
        self._result_error = result_error
        self._status = status

    async def result(self):
        if self._result_error is not None:
            raise self._result_error
        return self._result

    async def query(self, _):
        return self._status


class FakeClient:
    def __init__(self, handle):
        self._handle = handle

    def get_workflow_handle(self, workflow_id):
        return self._handle


class FakeDescription:
    def __init__(self, memo, workflow_id="epochvane/epochvane/parent-1"):
        self.id = workflow_id
        self._memo = memo

    async def memo(self):
        return self._memo


async def test_result_base_wins_over_memo_base():
    client = FakeClient(FakeHandle(result={"workspace": {"base": "final-base"}}))
    description = FakeDescription({"base": "memo-base"})

    assert await _parent_base_commit(client, description) == "final-base"


async def test_result_without_workspace_falls_back_to_memo():
    client = FakeClient(FakeHandle(result={"workspace": None}))
    description = FakeDescription({"base": "memo-base"})

    assert await _parent_base_commit(client, description) == "memo-base"


async def test_failed_result_falls_back_to_memo():
    client = FakeClient(FakeHandle(result_error=RuntimeError("no result")))
    description = FakeDescription({"base": "memo-base"})

    assert await _parent_base_commit(client, description) == "memo-base"


async def test_empty_memo_base_falls_back_to_status_query():
    status = SimpleNamespace(workspace=SimpleNamespace(base="query-base"))
    client = FakeClient(FakeHandle(result={"workspace": {"base": ""}}, status=status))
    description = FakeDescription({"base": ""})

    assert await _parent_base_commit(client, description) == "query-base"

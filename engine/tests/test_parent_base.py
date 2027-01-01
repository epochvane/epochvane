from types import SimpleNamespace

import pytest
from temporalio.service import RPCError, RPCStatusCode

from epochvane.orchestration.client import (
    _parent_base_commit,
    _parent_change,
    _parent_has_images,
    _routed_history_has_images,
    _scan_route_executions,
)
from epochvane.resolution import ChangeSummary, Continuation


def _unavailable():
    return RPCError("boom", RPCStatusCode.UNAVAILABLE, b"")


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


async def test_parent_change_validates_dict_result():
    client = FakeClient(
        FakeHandle(
            result={
                "change": {
                    "title": "Write a report",
                    "latest": "Add a footer",
                    "summary": "Scripted plan",
                    "request": "Write a report",
                }
            }
        )
    )

    assert await _parent_change(client, FakeDescription({})) == ChangeSummary(
        title="Write a report",
        latest="Add a footer",
        summary="Scripted plan",
        request="Write a report",
    )


async def test_parent_change_is_none_without_one():
    client = FakeClient(FakeHandle(result={"workspace": {"base": "base"}}))

    assert await _parent_change(client, FakeDescription({})) is None


async def test_parent_change_is_none_when_result_fails():
    client = FakeClient(FakeHandle(result_error=RuntimeError("no result")))

    assert await _parent_change(client, FakeDescription({})) is None


class FailingHistoryHandle:
    def fetch_history_events(self, page_size=1000):
        async def _raise():
            raise _unavailable()
            yield

        return _raise()


class FailingHistoryClient:
    def get_workflow_handle(self, workflow_id):
        return FailingHistoryHandle()


async def test_parent_has_images_is_fail_safe_on_history_lookup_failure():
    assert (
        await _parent_has_images(
            FailingHistoryClient(),
            FakeDescription({}),
            SimpleNamespace(namespace="epochvane"),
            "parent-1",
            None,
        )
        is True
    )


async def test_parent_has_images_short_circuits_on_existing_continuation():
    existing = Continuation(parent_uid="parent-1", branch="b", base="base", has_images=True)

    assert (
        await _parent_has_images(
            FailingHistoryClient(),
            FakeDescription({}),
            SimpleNamespace(namespace="epochvane"),
            "parent-1",
            existing,
        )
        is True
    )


class ListingClient:
    def __init__(self, fail_first=False, always_fail=False):
        self.queries = []
        self._fail_first = fail_first
        self._always_fail = always_fail

    def list_workflows(self, query, **_kwargs):
        self.queries.append(query)

        async def _iterate():
            if self._always_fail or (self._fail_first and len(self.queries) == 1):
                raise _unavailable()
            return
            yield

        return _iterate()


PREFIX_QUERY = (
    "WorkflowId STARTS_WITH 'epochvane-route/epochvane/parent-1/' AND WorkflowType='RouteWorkflow'"
)


async def test_routed_history_uses_prefix_query():
    client = ListingClient()

    assert await _routed_history_has_images(client, "epochvane", "parent-1") is False
    assert client.queries == [PREFIX_QUERY]


async def test_routed_history_falls_back_only_after_prefix_query_fails():
    client = ListingClient(fail_first=True)

    assert await _routed_history_has_images(client, "epochvane", "parent-1") is False
    assert client.queries == [PREFIX_QUERY, "WorkflowType='RouteWorkflow'"]


async def test_routed_history_propagates_when_both_queries_fail():
    client = ListingClient(always_fail=True)

    with pytest.raises(RPCError):
        await _routed_history_has_images(client, "epochvane", "parent-1")
    assert client.queries == [PREFIX_QUERY, "WorkflowType='RouteWorkflow'"]


class _StartedEvent:
    def WhichOneof(self, _):
        return "workflow_execution_started_event_attributes"

    workflow_execution_started_event_attributes = SimpleNamespace(
        input=SimpleNamespace(payloads=object())
    )


class _ScanHandle:
    def __init__(self, decoded):
        self._decoded = decoded

    def fetch_history_events(self, page_size=1):
        async def _iterate():
            yield _StartedEvent()

        return _iterate()


class ScanClient:
    def __init__(self, executions, attachments):
        self.queries = []
        self.handles = []
        self._executions = executions
        self._decoded = [SimpleNamespace(attachments=attachments)]
        self.data_converter = SimpleNamespace(decode=self._decode)

    async def _decode(self, _payloads, _types):
        return self._decoded

    def list_workflows(self, query, **_kwargs):
        self.queries.append(query)

        async def _iterate():
            for execution in self._executions:
                yield execution

        return _iterate()

    def get_workflow_handle(self, workflow_id, run_id=None):
        self.handles.append(workflow_id)
        return _ScanHandle(self._decoded)


PREFIX = "epochvane-route/epochvane/parent-1/"


def _execution(uid, run_id):
    return SimpleNamespace(id=uid, run_id=run_id)


async def test_scan_route_executions_finds_image_in_matching_route():
    client = ScanClient(
        [_execution(f"{PREFIX}abc", "run-1")], attachments=(SimpleNamespace(file="image-1.png"),)
    )

    assert await _scan_route_executions(client, "query", PREFIX) is True
    assert client.handles == [f"{PREFIX}abc"]


async def test_scan_route_executions_skips_other_parents_and_empty_routes():
    client = ScanClient(
        [
            _execution("epochvane-route/epochvane/other/abc", "run-2"),
            _execution(f"{PREFIX}def", "run-3"),
        ],
        attachments=(),
    )

    assert await _scan_route_executions(client, "query", PREFIX) is False
    assert client.handles == [f"{PREFIX}def"]

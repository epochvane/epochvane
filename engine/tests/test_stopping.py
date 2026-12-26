import pytest

from epochvane.orchestration.stopping import STOP_REPLY, is_stop_request


@pytest.mark.parametrize(
    "text",
    [
        "stop",
        "Stop!",
        "cancel this",
        "please stop",
        "stop the run now",
        "abort",
        "okay cancel it please",
        "stop working now",
        "please abort this run",
        "STOP NOW!",
        "cancel now please",
    ],
)
def test_stop_requests(text):
    assert is_stop_request(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "",
        "stop using tabs",
        "cancel that change",
        "don't stop",
        "add a stop button",
        "please stop using tabs",
        "cancel #12",
        "cancel 12",
        "stop 停止",
        "please stop, then deploy to production",
    ],
)
def test_not_stop_requests(text):
    assert is_stop_request(text) is False


def test_stop_reply():
    assert STOP_REPLY == "Stopping the run, as you asked."

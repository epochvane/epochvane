from datetime import UTC, datetime

import pytest

from epochvane.cli.main import environment_redactor
from epochvane.events import JsonlEventStore, Redactor, RunEvent
from epochvane.events.redaction import MASK


@pytest.mark.parametrize(
    ("text", "leak"),
    [
        ("curl -H 'Authorization: Bearer abcdef1234567890'", "abcdef1234567890"),
        ("OPENAI_API_KEY=sk-proj-abcdefghijklmnop", "sk-proj-abcdefghijklmnop"),
        ('{"api_key": "s3cr3t-value-123"}', "s3cr3t-value-123"),
        ("token: glpat-abcdefghijklmnopqrst", "glpat-abcdefghijklmnopqrst"),
        ("push with ghp_abcdefghijklmnopqrstuvwxyz0123", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
        ("AKIAABCDEFGHIJKLMNOP in logs", "AKIAABCDEFGHIJKLMNOP"),
        ("jwt eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl", "eyJzdWIiOiIx"),
    ],
)
def test_masks_credential_shaped_strings(text, leak):
    redacted = Redactor().text(text)
    assert leak not in redacted
    assert MASK in redacted


def test_keeps_ordinary_text():
    text = "Ran node --test: 7 passed, token budget fine"
    assert Redactor().text(text) == text


def test_masks_known_secret_values_anywhere():
    redactor = Redactor().with_secrets("opaque-value-42", "short")
    assert redactor.text("value=opaque-value-42.") == f"value={MASK}."
    assert redactor.text("short stays") == "short stays"


def test_environment_redactor_uses_secret_named_variables():
    redactor = environment_redactor({"MODEL_API_KEY": "plain-looking-1", "HOME": "/home/me"})
    assert redactor.text("got plain-looking-1 from /home/me") == f"got {MASK} from /home/me"


async def test_store_redacts_message_and_data(tmp_path):
    store = JsonlEventStore(tmp_path, redactor=Redactor().with_secrets("hunter2-value"))
    await store.emit(
        RunEvent(
            run="r1",
            at=datetime.now(UTC),
            kind="agent.tool",
            message="echo hunter2-value",
            data={"args": ["Bearer abcdefghijkl"], "nested": {"k": "hunter2-value"}},
        )
    )

    raw = (tmp_path / "r1.jsonl").read_text()
    assert "hunter2-value" not in raw
    assert "abcdefghijkl" not in raw
    assert store.read("r1")[0].message == f"echo {MASK}"

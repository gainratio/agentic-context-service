"""Suite-wide fixtures."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from agentic_context_service.config.settings import Settings
from agentic_context_service.testing.kafka import RecordedMessage

RECORDED = Path(__file__).parent / "fixtures/debezium"


@pytest.fixture(autouse=True)
def _ignore_developer_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tests configure Settings through the environment only, never a local .env file.
    monkeypatch.setitem(Settings.model_config, "env_file", None)


@pytest.fixture
def recorded_topic() -> Callable[[str], list[RecordedMessage]]:
    """Read back, byte for byte, what Debezium 3.2.1 sent on the Compose stack.

    `<table>-<replica identity>` holds six messages: insert BOOT-1, insert SOCK-1, delete BOOT-1,
    the empty message that follows a delete, update SOCK-1, insert BOOT-1 again.
    `pricing_rules-deleted-during-snapshot` holds four: the first read of BOOT-1 and SOCK-1, then
    the delete of BOOT-1 made while that read was still running, and its empty message.
    `pricing_rules-long-<replica identity>` holds two: insert LONG-1, which has a long text and two
    jobs, then take the job `customer-support` off. The change has the text only with `full`.
    """

    def read(name: str) -> list[RecordedMessage]:
        lines = (RECORDED / f"{name}.tsv").read_text(encoding="utf-8").splitlines()
        return [_recorded_message(name, offset, line) for offset, line in enumerate(lines)]

    return read


def _recorded_message(topic: str, offset: int, line: str) -> RecordedMessage:
    """Parse `key<tab>value`, where Kafka's console consumer prints a missing value as null."""
    key, value = line.split("\t")
    return RecordedMessage(topic, offset, key.encode(), None if value == "null" else value.encode())

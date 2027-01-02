"""An in-memory stand-in for the aiokafka consumer."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any, Self


@dataclass(frozen=True, slots=True)
class RecordedMessage:
    """One message as Kafka stores it. The empty message that follows a delete has no value."""

    topic: str
    offset: int
    key: bytes | None
    value: bytes | None
    partition: int = 0


class FakeKafkaConsumer:
    """Hand out the messages of a topic to a group that reads it for the first time.

    As with aiokafka, an error in `value_deserializer` stops the reader.
    """

    def __init__(self, messages: Iterable[RecordedMessage]) -> None:
        self._messages = iter(messages)
        self._deserialize: Callable[[bytes | None], Any] | None = None
        self._commits_by_itself = True
        self.commits = 0
        self.stopped = False

    def connect(
        self,
        *_topics: str,
        value_deserializer: Callable[[bytes | None], Any] | None = None,
        enable_auto_commit: bool = True,
        auto_offset_reset: str = "latest",
        **_settings: object,
    ) -> Self:
        """Take the place of the `aiokafka.AIOKafkaConsumer` class, with its defaults."""
        self._deserialize = value_deserializer
        self._commits_by_itself = enable_auto_commit
        if auto_offset_reset != "earliest":
            self._messages = iter(())  # It starts after the last message there is.
        return self

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> RecordedMessage:
        try:
            message = next(self._messages)
        except StopIteration as error:
            raise StopAsyncIteration from error
        self.commits += self._commits_by_itself
        if self._deserialize is None:
            return message
        return replace(message, value=self._deserialize(message.value))

    async def start(self) -> None:
        """Connecting is instant."""

    async def commit(self) -> None:
        self.commits += 1

    async def stop(self) -> None:
        self.stopped = True

"""Turn raw Kafka messages into JSON objects, in one place for every consumer here."""

from __future__ import annotations

import json
from typing import Any, Protocol


class KafkaMessage(Protocol):
    """The parts of an aiokafka record that this package reads."""

    @property
    def topic(self) -> str: ...
    @property
    def partition(self) -> int: ...
    @property
    def offset(self) -> int: ...
    @property
    def key(self) -> bytes | None: ...
    @property
    def value(self) -> bytes | None: ...


class UnusableMessageError(ValueError):
    """The message itself is at fault, so reading it again can never help."""


def decode_json_object(value: bytes | None) -> dict[str, Any] | None:
    """Return the JSON object in a message, or None for the empty one that follows a delete.

    Call this on the raw bytes. Passed to the Kafka client as `value_deserializer`, an error
    here would stop the client before the message could be set aside.
    """
    if value is None:
        return None
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError) as error:
        raise UnusableMessageError(f"message is not a JSON object: {error}") from error
    if not isinstance(decoded, dict):
        raise UnusableMessageError("message is not a JSON object")
    return decoded

"""Raw Kafka bytes become a JSON object, nothing at all, or a clear refusal."""

from __future__ import annotations

import pytest

from agentic_context_service.adapters.kafka import UnusableMessageError, decode_json_object


def test_a_json_object_is_decoded() -> None:
    assert decode_json_object(b'{"op":"c"}') == {"op": "c"}


def test_the_empty_message_after_a_delete_holds_nothing_to_apply() -> None:
    assert decode_json_object(None) is None


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(b"", id="no bytes"),
        pytest.param(b"not json", id="not json"),
        pytest.param(b'{"op":"c"', id="cut short"),
        pytest.param(b'{"op":"\xff"}', id="not utf-8"),
        pytest.param(b"[" * 200_000, id="nested too deeply"),
        pytest.param(b'["op"]', id="an array"),
        pytest.param(b"null", id="a json null"),
    ],
)
def test_bytes_that_are_not_a_json_object_are_refused(value: bytes) -> None:
    with pytest.raises(UnusableMessageError, match="not a JSON object"):
        decode_json_object(value)

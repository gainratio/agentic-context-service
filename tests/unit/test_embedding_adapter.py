"""The optional sentence-transformer adapter loads its model once under concurrency."""

from __future__ import annotations

import sys
import threading
import time
from types import SimpleNamespace

import pytest

from agentic_context_service.adapters.embedding import (
    VECTOR_DIMENSIONS,
    SentenceTransformerEmbedder,
)


def test_lazy_model_load_is_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    count = 0
    count_lock = threading.Lock()

    class FakeModel:
        def __init__(self, model_id: str) -> None:
            nonlocal count
            with count_lock:
                count += 1

        def encode(self, text: str, normalize_embeddings: bool) -> list[float]:
            del text, normalize_embeddings
            return [0.0] * VECTOR_DIMENSIONS

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=FakeModel),
    )
    embedder = SentenceTransformerEmbedder("fake-model")
    barrier = threading.Barrier(6)
    threads = [
        threading.Thread(target=_load_after_barrier, args=(embedder, barrier)) for _ in range(6)
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert count == 1
    assert embedder.model_id == "fake-model"


def test_concurrent_encodes_do_not_overlap_on_the_model(monkeypatch: pytest.MonkeyPatch) -> None:
    state = {"active": 0, "max_active": 0}
    state_lock = threading.Lock()

    class FakeModel:
        def __init__(self, model_id: str) -> None:
            del model_id

        def encode(self, text: str, normalize_embeddings: bool) -> list[float]:
            del text, normalize_embeddings
            with state_lock:
                state["active"] += 1
                state["max_active"] = max(state["max_active"], state["active"])
            time.sleep(0.02)
            with state_lock:
                state["active"] -= 1
            return [0.0] * VECTOR_DIMENSIONS

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=FakeModel),
    )
    embedder = SentenceTransformerEmbedder("fake-model")
    barrier = threading.Barrier(4)
    threads = [
        threading.Thread(target=_encode_after_barrier, args=(embedder, barrier)) for _ in range(4)
    ]

    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert state["max_active"] == 1


def _encode_after_barrier(
    embedder: SentenceTransformerEmbedder,
    barrier: threading.Barrier,
) -> None:
    barrier.wait()
    embedder._encode("text")


def _load_after_barrier(
    embedder: SentenceTransformerEmbedder,
    barrier: threading.Barrier,
) -> None:
    barrier.wait()
    embedder._load_model()

"""Wait for a real OpenSearch service before running an integration proof."""

from __future__ import annotations

import asyncio
import time

from opensearchpy import AsyncOpenSearch

DEFAULT_TIMEOUT_SECONDS = 180.0
POLL_SECONDS = 0.5


async def wait_for_opensearch(
    url: str, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
) -> None:
    """Block until the cluster reports yellow or green, or raise on timeout."""
    deadline = time.monotonic() + timeout_seconds
    client = AsyncOpenSearch(hosts=[url])
    try:
        while time.monotonic() < deadline:
            if await _is_ready(client):
                return
            await asyncio.sleep(POLL_SECONDS)
        raise TimeoutError(
            f"OpenSearch at {url} did not become ready within {timeout_seconds} seconds"
        )
    finally:
        await client.close()


async def _is_ready(client: AsyncOpenSearch) -> bool:
    try:
        health = await client.cluster.health(wait_for_status="yellow")
    except Exception:
        return False
    return health.get("status") in {"green", "yellow"}

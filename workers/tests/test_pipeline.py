"""The pipeline's background tasks."""

import asyncio

import pytest

from workers import pipeline

pytestmark = pytest.mark.anyio


async def test_connectivity_monitor_waits_one_interval_before_its_first_check(
    monkeypatch,
):
    """Otherwise every start raises a disconnect alert for each vehicle, because
    they all look offline until their first heartbeat is stored."""
    monkeypatch.setattr(pipeline, "STATS_INTERVAL_S", 0.2)
    checks: list[list[str]] = []

    class Worker:
        async def check_connectivity_alerts(self, tenant_ids: list[str]) -> int:
            checks.append(tenant_ids)
            return 0

    task = asyncio.create_task(pipeline.monitor_connectivity(Worker(), ["t-acme"]))
    try:
        await asyncio.sleep(0.05)
        assert checks == []
        await asyncio.sleep(0.3)
        assert checks == [["t-acme"]]
    finally:
        task.cancel()

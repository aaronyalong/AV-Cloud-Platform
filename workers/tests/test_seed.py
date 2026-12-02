"""Seeding the demo fleet."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from avdata.messages import Envelope
from avdata.mongo import TenantDocuments
from workers.seed import seed_demo_fleet
from workers.simulator import build_fleet

pytestmark = pytest.mark.anyio


async def test_seed_gives_the_demo_owner_their_vehicle_and_can_be_repeated(
    worker, pg_url
):
    owner_engine = create_async_engine(pg_url("av_owner"))
    superuser = create_async_engine(pg_url("postgres"))
    try:
        await seed_demo_fleet(owner_engine)  # the worker fixture already seeded once
        async with superuser.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT vehicle_id, owner_user_id FROM vehicle"
                    " WHERE tenant_id = 't-acme' ORDER BY vehicle_id"
                )
            )
            assert [tuple(row) for row in rows] == [
                ("veh-07", "owner@example.com"),
                ("veh-09", None),
                ("veh-12", None),
            ]
    finally:
        await owner_engine.dispose()
        await superuser.dispose()


async def test_external_vehicle_is_registered_for_an_outside_agent(worker, pg_url):
    """carla-01 is for a CARLA bridge: its data is accepted once it is seeded,
    and the simulator never drives it."""

    def message(channel: str, data: dict) -> dict:
        return Envelope(
            msg_id=uuid.uuid4().hex,
            tenant_id="t-acme",
            vehicle_id="carla-01",
            run_id="carla-run-1",
            ts=datetime.now(UTC),
            channel=channel,
            data=data,
        ).to_message()

    sample = {
        "speed_kmh": 42.5,
        "x": 118.2,
        "y": -64.9,
        "heading_deg": 271.0,
        "throttle": 0.6,
        "brake": 0.0,
        "steer": -0.05,
    }
    owner_engine = create_async_engine(pg_url("av_owner"))
    superuser = create_async_engine(pg_url("postgres"))
    try:
        assert await worker.handle(message("heartbeat", {})) == "rejected"
        await seed_demo_fleet(owner_engine, external=True)
        assert await worker.handle(message("heartbeat", {})) == "heartbeat"
        assert await worker.handle(message("telemetry", sample)) == "telemetry"
        collision = {"type": "collision", "severity": "high", "speed_kmh": 42.5}
        assert await worker.handle(message("event", collision)) == "event"

        alerts = await TenantDocuments(worker.mongo_db, "t-acme").alerts(
            vehicle_id="carla-01", active_only=True
        )
        assert [a["alert_type"] for a in alerts] == ["Collision Detected"]
        assert "carla-01" not in [v.vehicle_id for v in build_fleet(traffic=True)]
    finally:
        # The test database is shared, and other tests expect only the demo fleet.
        async with superuser.begin() as conn:
            for table in ("iot_device", "vehicle"):
                await conn.execute(
                    text(f"DELETE FROM {table} WHERE vehicle_id = 'carla-01'")
                )
        await owner_engine.dispose()
        await superuser.dispose()

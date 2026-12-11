"""The simulated fleet: demo vehicles, plus traffic that only drives."""

import math
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from avdata.messages import Envelope
from workers.queue import InProcessQueue
from workers.seed import DEMO_FLEET, TRAFFIC_FLEET, seed_demo_fleet
from workers.simulator import Simulator, build_fleet

DEMO_IDS = ["veh-07", "veh-09", "veh-12", "veh-01"]
TRAFFIC_IDS = ["veh-21", "veh-23", "veh-26", "veh-02"]


def test_default_fleet_is_the_demo_vehicles_each_on_its_own_track():
    fleet = build_fleet(traffic=False)
    assert [v.vehicle_id for v in fleet] == DEMO_IDS
    assert all(v.collides for v in fleet)
    assert len({v.radius_m for v in fleet}) == len(fleet)


def test_traffic_shares_its_tenants_tracks_and_never_collides():
    fleet = build_fleet(traffic=True)
    demo = {v.vehicle_id: v for v in fleet if v.collides}
    traffic = [v for v in fleet if not v.collides]
    assert list(demo) == DEMO_IDS
    assert [v.vehicle_id for v in traffic] == TRAFFIC_IDS

    for vehicle, partner_id in zip(traffic, DEMO_IDS, strict=True):
        partner = demo[partner_id]
        assert vehicle.tenant_id == partner.tenant_id
        assert vehicle.radius_m == partner.radius_m
        assert vehicle.angle - partner.angle == pytest.approx(math.pi)


def test_vehicle_ids_are_unique_within_each_tenant():
    for tenant_id, (_, vehicles) in DEMO_FLEET.items():
        ids = [v for v, _ in vehicles + TRAFFIC_FLEET.get(tenant_id, [])]
        assert len(ids) == len(set(ids))


def test_a_calm_fleet_drives_without_collisions_or_sound_clips():
    calm = Simulator(InProcessQueue(), run_id="r1", traffic=True, calm=True)
    assert len(calm.vehicles) == 8
    assert not any(v.collides for v in calm.vehicles)


def test_simulator_only_adds_traffic_when_asked():
    assert len(Simulator(InProcessQueue(), run_id="r1").vehicles) == 4
    assert len(Simulator(InProcessQueue(), run_id="r1", traffic=True).vehicles) == 8


@pytest.mark.anyio
async def test_seeding_with_traffic_registers_the_extra_vehicles(worker, pg_url):
    def heartbeat() -> dict:
        return Envelope(
            msg_id=uuid.uuid4().hex,
            tenant_id="t-acme",
            vehicle_id="veh-21",
            run_id="r1",
            ts=datetime.now(UTC),
            channel="heartbeat",
            data={},
        ).to_message()

    owner = create_async_engine(pg_url("av_owner"))
    superuser = create_async_engine(pg_url("postgres"))
    try:
        # Unregistered until the traffic fleet is seeded.
        assert await worker.handle(heartbeat()) == "rejected"
        await seed_demo_fleet(owner, traffic=True)
        assert await worker.handle(heartbeat()) == "heartbeat"
        async with superuser.connect() as conn:
            devices = await conn.scalar(
                text("SELECT count(*) FROM iot_device WHERE vehicle_id = ANY(:ids)"),
                {"ids": TRAFFIC_IDS},
            )
        assert devices == len(TRAFFIC_IDS)
    finally:
        # The test database is shared, and other tests expect only the demo fleet.
        async with superuser.begin() as conn:
            for table in ("managed_sensor", "iot_device", "vehicle"):
                await conn.execute(
                    text(f"DELETE FROM {table} WHERE vehicle_id = ANY(:ids)"),
                    {"ids": TRAFFIC_IDS},
                )
        await owner.dispose()
        await superuser.dispose()

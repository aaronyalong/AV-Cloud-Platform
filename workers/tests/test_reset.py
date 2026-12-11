"""Resetting the demo: history is cleared, the fleet and its settings are kept."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from avdata.messages import Envelope
from avdata.models import ModelRegistry
from avdata.mongo import TenantDocuments
from avdata.postgres import tenant_transaction
from workers.audio import DEFAULT_VERSION, MODEL_NAME
from workers.reset import reset_model, reset_tenant

pytestmark = pytest.mark.anyio

ACME, BETA = "t-acme", "t-beta"


@pytest.fixture
async def owner(pg_url):
    engine = create_async_engine(pg_url("av_owner"))
    yield engine
    await engine.dispose()


def message(tenant_id: str, vehicle_id: str, channel: str, data: dict, n: int) -> dict:
    return Envelope(
        msg_id=f"{tenant_id}-{vehicle_id}-{channel}-{n}",
        tenant_id=tenant_id,
        vehicle_id=vehicle_id,
        run_id="run-rehearsal",
        ts=datetime.now(UTC),
        channel=channel,
        data=data,
    ).to_message()


async def rehearse(worker, owner) -> None:
    """Leave behind what a rehearsal does: data for both tenants, one vehicle
    still connected (veh-09) and one that has gone quiet (veh-07)."""
    for tenant_id, vehicle_id in ((ACME, "veh-07"), (ACME, "veh-09"), (BETA, "veh-01")):
        sample = {"speed_kmh": 30.0, "x": 1.0, "y": 2.0, "heading_deg": 90.0}
        sample |= {"throttle": 0.2, "brake": 0.0, "steer": 0.0}
        for channel, data in (
            ("heartbeat", {}),
            ("telemetry", sample),
            ("event", {"type": "collision", "severity": "high"}),
        ):
            await worker.handle(message(tenant_id, vehicle_id, channel, data, 1))
    async with tenant_transaction(owner, ACME) as conn:
        await conn.execute(
            text(
                "UPDATE iot_device SET last_heartbeat_at = :then"
                " WHERE vehicle_id = 'veh-07'"
            ),
            {"then": datetime.now(UTC) - timedelta(minutes=10)},
        )
        await conn.execute(
            text(
                "INSERT INTO vehicle_command"
                " (command_id, tenant_id, vehicle_id, command, status)"
                " VALUES (gen_random_uuid(), :t, 'veh-07', 'PULL_OVER', 'SENT')"
            ),
            {"t": ACME},
        )


async def heartbeats(owner, tenant_id: str) -> dict[str, datetime | None]:
    async with tenant_transaction(owner, tenant_id) as conn:
        rows = await conn.execute(
            text("SELECT vehicle_id, last_heartbeat_at FROM iot_device")
        )
        return dict(rows.all())


async def test_reset_clears_one_tenants_history_and_keeps_the_fleet(worker, owner):
    await rehearse(worker, owner)
    acme = TenantDocuments(worker.mongo_db, ACME)
    beta = TenantDocuments(worker.mongo_db, BETA)
    await acme.update_alert_preferences(enabled_types={"Collision Detected": False})
    before = await acme.history_counts()
    assert before == {"alerts": 2, "events": 2, "telemetry": 2}
    untouched = await beta.history_counts()

    counts = await reset_tenant(owner, worker.mongo_db, ACME)

    # Other tests leave sensor commands behind, so only check they are gone.
    counts.pop("sensor_command")
    assert counts == {**before, "vehicle_command": 1, "disconnected_vehicles": 1}
    async with tenant_transaction(owner, ACME) as conn:
        for table in ("vehicle_command", "sensor_command"):
            assert await conn.scalar(text(f"SELECT count(*) FROM {table}")) == 0
    assert await acme.history_counts() == {"alerts": 0, "events": 0, "telemetry": 0}
    assert (await acme.get_alert_preferences())["enabled_types"]["Collision Detected"]
    connected = await heartbeats(owner, ACME)
    assert connected["veh-07"] is None  # was Offline: now Never connected
    assert connected["veh-09"] is not None  # still connected: left alone
    assert set(connected) == {"veh-07", "veh-09", "veh-12"}
    # The other tenant keeps everything.
    assert await beta.history_counts() == untouched
    assert (await heartbeats(owner, BETA))["veh-01"] is not None


async def test_a_vehicle_can_raise_the_same_alert_again_after_a_reset(worker, owner):
    await rehearse(worker, owner)
    acme = TenantDocuments(worker.mongo_db, ACME)

    await worker.handle(message(ACME, "veh-09", "event", {"type": "collision"}, 2))
    assert len(await acme.alerts(vehicle_id="veh-09")) == 1  # the open one blocks it

    await reset_tenant(owner, worker.mongo_db, ACME)
    await worker.handle(message(ACME, "veh-09", "event", {"type": "collision"}, 3))
    assert len(await acme.alerts(vehicle_id="veh-09")) == 1
    # A quiet vehicle raises no disconnect alert once it is Never connected.
    await worker.check_connectivity_alerts([ACME])
    assert await acme.alerts(vehicle_id="veh-07") == []


async def test_a_dry_run_counts_and_changes_nothing(worker, owner):
    await rehearse(worker, owner)
    acme = TenantDocuments(worker.mongo_db, ACME)
    before = await acme.history_counts()

    counts = await reset_tenant(owner, worker.mongo_db, ACME, dry_run=True)

    assert counts["alerts"] == 2
    assert counts["vehicle_command"] == 1
    assert counts["disconnected_vehicles"] == 1
    assert await acme.history_counts() == before
    assert (await heartbeats(owner, ACME))["veh-07"] is not None


async def test_reset_puts_the_default_model_version_back_and_keeps_the_history(worker):
    registry = ModelRegistry(worker.mongo_db)
    assert await reset_model(worker.mongo_db) is None  # nothing deployed yet
    for version in (DEFAULT_VERSION, "2.0"):
        await registry.register(
            MODEL_NAME, version, description="", classes=[], hazards=[], metrics={}
        )
        await registry.deploy(MODEL_NAME, version, "test")

    assert await reset_model(worker.mongo_db, dry_run=True) == "2.0"
    assert (await registry.deployed(MODEL_NAME))["version"] == "2.0"

    assert await reset_model(worker.mongo_db) == "2.0"
    assert (await registry.deployed(MODEL_NAME))["version"] == DEFAULT_VERSION
    assert len(await registry.deployments(MODEL_NAME)) == 3
    assert await reset_model(worker.mongo_db) is None  # already the default

"""Put the demo back to a clean start: no alerts, events, telemetry, or commands.

    make reset                    # or: uv run --env-file .env python -m workers.reset
    make reset ARGS="--dry-run"   # only count what would be cleared

Run it before a demo. An alert left open by an earlier rehearsal stops a new
alert of the same type for that vehicle, so a scenario can appear to do
nothing. It is safe while `make demo` is running: the vehicles keep driving
and their data builds up again.

Cleared, for every demo tenant: alerts, events (with their detections),
telemetry, vehicle and sensor commands, and changes to the alert rules.
Vehicles that are not connected go back to Never connected, so they raise no
disconnect alert. The audio model goes back to its default version.

Kept: tenants, vehicles, sensors and their settings, the model versions and
deployment history, and uploaded media files.

Runs as av_owner, because av_app may not delete.
"""

import argparse
import asyncio
import os

from pymongo.asynchronous.database import AsyncDatabase
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from avdata import mongo as avmongo
from avdata.connectivity import NEVER_CONNECTED, ONLINE, connectivity_status
from avdata.models import ModelRegistry
from avdata.mongo import TenantDocuments
from avdata.postgres import tenant_transaction
from workers.audio import DEFAULT_VERSION, MODEL_NAME
from workers.seed import DEMO_FLEET

COMMAND_TABLES = ("vehicle_command", "sensor_command")


async def reset_tenant(
    owner_engine: AsyncEngine,
    mongo_db: AsyncDatabase,
    tenant_id: str,
    dry_run: bool = False,
) -> dict[str, int]:
    """Clear one tenant's demo history. Returns how much of each kind there was."""
    docs = TenantDocuments(mongo_db, tenant_id)
    counts = await (docs.history_counts() if dry_run else docs.clear_history())

    async with tenant_transaction(owner_engine, tenant_id) as conn:
        for table in COMMAND_TABLES:
            statement = (
                f"SELECT count(*) FROM {table} WHERE tenant_id = :t"
                if dry_run
                else f"DELETE FROM {table} WHERE tenant_id = :t"
            )
            result = await conn.execute(text(statement), {"t": tenant_id})
            counts[table] = result.scalar_one() if dry_run else result.rowcount

        # A vehicle that is connected keeps its heartbeat. Any other would be
        # Offline, and the connectivity check would raise its alert again.
        now = await conn.scalar(text("SELECT now()"))
        devices = await conn.execute(
            text(
                "SELECT vehicle_id, last_heartbeat_at, last_disconnect_at"
                " FROM iot_device WHERE tenant_id = :t"
            ),
            {"t": tenant_id},
        )
        idle = [
            vehicle_id
            for vehicle_id, heartbeat, disconnect in devices
            if connectivity_status(now, heartbeat, disconnect)
            not in (ONLINE, NEVER_CONNECTED)
        ]
        counts["disconnected_vehicles"] = len(idle)
        if idle and not dry_run:
            params = {"t": tenant_id, "vehicles": idle}
            await conn.execute(
                text(
                    "UPDATE iot_device"
                    " SET last_heartbeat_at = NULL, last_disconnect_at = NULL"
                    " WHERE tenant_id = :t AND vehicle_id = ANY(:vehicles)"
                ),
                params,
            )
            await conn.execute(
                text(
                    "UPDATE vehicle SET last_seen_at = NULL"
                    " WHERE tenant_id = :t AND vehicle_id = ANY(:vehicles)"
                ),
                params,
            )
    return counts


async def reset_model(mongo_db: AsyncDatabase, dry_run: bool = False) -> str | None:
    """Deploy the default audio model version again. Returns the version it
    replaced, or None if the default was already in use or nothing is deployed.
    """
    registry = ModelRegistry(mongo_db)
    current = await registry.deployed(MODEL_NAME)
    if current is None or current["version"] == DEFAULT_VERSION:
        return None
    if not dry_run:
        await registry.deploy(
            MODEL_NAME, DEFAULT_VERSION, "demo reset", "Back to the default for a demo"
        )
    return current["version"]


def summary(tenant_id: str, counts: dict[str, int], dry_run: bool) -> str:
    return (
        f"{tenant_id}: {'would clear' if dry_run else 'cleared'}"
        f" {counts['alerts']} alerts, {counts['events']} events,"
        f" {counts['telemetry']} telemetry buckets,"
        f" {counts['vehicle_command']} vehicle commands,"
        f" {counts['sensor_command']} sensor commands;"
        f" {counts['disconnected_vehicles']} disconnected vehicles"
        f" {'would go' if dry_run else 'set'} back to Never connected"
    )


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="count what would be cleared, and stop"
    )
    args = parser.parse_args()

    settings = {}
    for name in ("OWNER_DATABASE_URL", "MONGO_URL", "MONGO_DB"):
        settings[name] = os.environ.get(name)
        if not settings[name]:
            raise SystemExit(f"{name} is not set. Run with --env-file .env")

    engine = create_async_engine(settings["OWNER_DATABASE_URL"])
    client = avmongo.connect(settings["MONGO_URL"])
    mongo_db = client[settings["MONGO_DB"]]
    try:
        for tenant_id in DEMO_FLEET:
            counts = await reset_tenant(engine, mongo_db, tenant_id, args.dry_run)
            print(summary(tenant_id, counts, args.dry_run))
        replaced = await reset_model(mongo_db, args.dry_run)
        if replaced:
            verb = "would go" if args.dry_run else "is"
            print(f"{MODEL_NAME}: {verb} back to {DEFAULT_VERSION} (was {replaced})")
    finally:
        await engine.dispose()
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())

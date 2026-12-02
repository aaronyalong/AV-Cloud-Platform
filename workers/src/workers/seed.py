"""Seed the demo tenants, vehicles, and IoT devices. Safe to run repeatedly.

    uv run --env-file .env python -m workers.seed

Runs as av_owner, because av_app can't create tenants. Row-level security
still applies (FORCE), so each tenant's rows are written inside that
tenant's transaction.
"""

import asyncio
import io
import math
import os
import struct
import wave
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from avdata.media import MediaStore, open_media_store
from avdata.postgres import tenant_transaction
from workers.devices import seed_sensors

# tenant_id -> (tenant name, [(vehicle_id, vehicle name), ...])
DEMO_FLEET: dict[str, tuple[str, list[tuple[str, str]]]] = {
    "t-acme": (
        "Acme Logistics",
        [
            ("veh-07", "Delivery van 07"),
            ("veh-09", "Box truck 09"),
            ("veh-12", "Shuttle 12"),
        ],
    ),
    "t-beta": ("Beta Mobility", [("veh-01", "Robotaxi 01")]),
}

# tenant_id -> [(vehicle_id, vehicle name), ...]. Extra vehicles for the running
# demo, so the fleet map has traffic. They only drive: no scripted collisions.
TRAFFIC_FLEET: dict[str, list[tuple[str, str]]] = {
    "t-acme": [
        ("veh-21", "Delivery van 21"),
        ("veh-23", "Box truck 23"),
        ("veh-26", "Shuttle 26"),
    ],
    "t-beta": [("veh-02", "Robotaxi 02")],
}


# tenant_id -> [(vehicle_id, vehicle name), ...]. Vehicles that an outside
# agent reports for, such as a CARLA bridge posting to /internal/v1/ingest.
# They are registered so their messages are accepted; the simulator does not
# drive them, and they have no simulated sensors.
EXTERNAL_FLEET: dict[str, list[tuple[str, str]]] = {
    "t-acme": [("carla-01", "CARLA vehicle 01")],
}

# (tenant_id, vehicle_id) -> the user who owns the vehicle. A signed-in vehicle
# owner sees only their own vehicles; the address matches the API's demo owner.
VEHICLE_OWNERS: dict[tuple[str, str], str] = {
    ("t-acme", "veh-07"): "owner@example.com",
}


def device_id(vehicle_id: str) -> str:
    return f"dev-{vehicle_id}"


async def seed_demo_fleet(
    owner_engine: AsyncEngine, traffic: bool = False, external: bool = False
) -> None:
    """Seed DEMO_FLEET, plus TRAFFIC_FLEET and EXTERNAL_FLEET when asked."""
    for tenant_id, (tenant_name, demo_vehicles) in DEMO_FLEET.items():
        simulated = demo_vehicles + (
            TRAFFIC_FLEET.get(tenant_id, []) if traffic else []
        )
        reported = EXTERNAL_FLEET.get(tenant_id, []) if external else []
        vehicles = simulated + reported
        async with tenant_transaction(owner_engine, tenant_id) as conn:
            await conn.execute(
                text(
                    "INSERT INTO tenant (tenant_id, name) VALUES (:t, :name)"
                    " ON CONFLICT DO NOTHING"
                ),
                {"t": tenant_id, "name": tenant_name},
            )
            for vehicle_id, name in vehicles:
                params = {"t": tenant_id, "v": vehicle_id, "name": name}
                await conn.execute(
                    text(
                        "INSERT INTO vehicle (tenant_id, vehicle_id, name)"
                        " VALUES (:t, :v, :name) ON CONFLICT DO NOTHING"
                    ),
                    params,
                )
                await conn.execute(
                    text(
                        "INSERT INTO iot_device (device_id, tenant_id, vehicle_id, thing_name)"
                        " VALUES (:d, :t, :v, :thing) ON CONFLICT DO NOTHING"
                    ),
                    {
                        **params,
                        "d": device_id(vehicle_id),
                        "thing": f"{tenant_id}-{vehicle_id}",
                    },
                )

                if (vehicle_id, name) in simulated:
                    await seed_sensors(conn, tenant_id, vehicle_id)
                # An UPDATE, so vehicles seeded before owners existed get one too.
                await conn.execute(
                    text(
                        "UPDATE vehicle SET owner_user_id = :owner"
                        " WHERE vehicle_id = :v"
                        " AND owner_user_id IS DISTINCT FROM :owner"
                    ),
                    {
                        "v": vehicle_id,
                        "owner": VEHICLE_OWNERS.get((tenant_id, vehicle_id)),
                    },
                )


# One camera frame and one audio clip per demo vehicle for local media previews.
SAMPLE_FRAME_KEY = "{tenant_id}/run-demo/{vehicle_id}/camera/frame-0001.svg"
SAMPLE_AUDIO_KEY = "{tenant_id}/run-demo/{vehicle_id}/audio/clip-0001.wav"
SAMPLE_FRAME_SVG = """<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360">
<rect width="640" height="360" fill="#1d2330"/>
<text x="320" y="170" fill="#e6e9ee" font-family="sans-serif" font-size="32" text-anchor="middle">{vehicle_id} camera</text>
<text x="320" y="215" fill="#9aa4b2" font-family="sans-serif" font-size="20" text-anchor="middle">{tenant_id} · sample frame</text>
</svg>
"""


def _sample_wav_bytes(seconds: float = 2.0, rate: int = 16000) -> bytes:
    """Synthesize a short sweeping-siren 16-bit mono WAV clip using stdlib only."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        frames = bytearray()
        for idx in range(int(seconds * rate)):
            t = idx / rate
            freq = 680.0 + 360.0 * math.sin(2.0 * math.pi * 0.6 * t)
            sample = int(10000 * math.sin(2.0 * math.pi * freq * t))
            frames += struct.pack("<h", sample)
        wav.writeframes(bytes(frames))
    return buf.getvalue()


def seed_demo_media(store: MediaStore) -> list[str]:
    """Store sample frames and audio clips in S3 or its local stand-in."""
    keys = []
    wav_bytes = _sample_wav_bytes()
    for tenant_id, (_, demo_vehicles) in DEMO_FLEET.items():
        vehicles = demo_vehicles + TRAFFIC_FLEET.get(tenant_id, [])
        for vehicle_id, _ in vehicles:
            frame_key = SAMPLE_FRAME_KEY.format(
                tenant_id=tenant_id, vehicle_id=vehicle_id
            )
            frame = SAMPLE_FRAME_SVG.format(tenant_id=tenant_id, vehicle_id=vehicle_id)
            store.save_bytes(tenant_id, frame_key, frame.encode())
            keys.append(frame_key)

            audio_key = SAMPLE_AUDIO_KEY.format(
                tenant_id=tenant_id, vehicle_id=vehicle_id
            )
            store.save_bytes(tenant_id, audio_key, wav_bytes)
            keys.append(audio_key)
    return keys


async def main() -> None:
    url = os.environ.get("OWNER_DATABASE_URL")
    if not url:
        raise SystemExit("OWNER_DATABASE_URL is not set. Run with --env-file .env")
    engine = create_async_engine(url)
    try:
        await seed_demo_fleet(engine, traffic=True, external=True)
    finally:
        await engine.dispose()
    for tenant_id, (_, vehicles) in DEMO_FLEET.items():
        everything = (
            vehicles
            + TRAFFIC_FLEET.get(tenant_id, [])
            + EXTERNAL_FLEET.get(tenant_id, [])
        )
        print(f"{tenant_id}: {', '.join(v for v, _ in everything)}")
    store = open_media_store(
        Path(os.environ.get("MEDIA_DIR", "media")),
        b"",
        os.environ.get("MEDIA_BUCKET"),
        os.environ.get("AWS_REGION"),
    )
    keys = seed_demo_media(store)
    print(f"media: {len(keys)} sample frames, e.g. {keys[0]}")


if __name__ == "__main__":
    asyncio.run(main())

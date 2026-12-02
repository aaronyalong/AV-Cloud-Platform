"""Shared reporting: real alert state, full exports, history and tenant boundaries."""

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from avdata import mongo as avmongo
from avdata.messages import Envelope
from avdata.mongo import ALERTS
from workers.devices import SensorAgent
from workers.ingest import IngestWorker
from workers.queue import InProcessQueue
from workers.simulator import Simulator

ACME = {"X-Tenant-Id": "t-acme"}
BETA = {"X-Tenant-Id": "t-beta"}
REPORT = "/api/v1/stats/alerts"


@pytest.fixture(autouse=True)
def clean_alerts(seeded, mongo_url):
    async def clear():
        client = avmongo.connect(mongo_url)
        try:
            await client["av_test"][ALERTS].delete_many({})
        finally:
            await client.close()

    anyio.run(clear)


def create(client, headers=ACME, vehicle="veh-07", description=None):
    response = client.post(
        "/api/v1/alerts",
        headers=headers,
        json={
            "vehicle_id": vehicle,
            "alert_type": "Collision Detected",
            "severity": "high",
            "description": description,
        },
    )
    assert response.status_code == 201
    return response.json()


def test_reports_follow_shared_alert_lifecycle_and_isolate_tenants(client):
    alert = create(client)
    create(client, BETA, "veh-01")
    path = f"/api/v1/alerts/{alert['alert_id']}"
    assert (
        client.patch(path, headers=ACME, json={"status": "ACKNOWLEDGED"}).status_code
        == 200
    )
    assert client.get("/api/v1/dashboard/summary", headers=ACME).status_code == 200
    assert (
        client.patch(path, headers=ACME, json={"status": "FALSE_ALARM"}).status_code
        == 200
    )
    data = client.get(REPORT, headers=ACME).json()
    assert data["tenant_id"] == "t-acme"
    summary = data["summary"]
    assert (summary["total"], summary["open"], summary["closed"]) == (1, 0, 1)
    assert summary["false_alarm_rate"] == 1
    assert summary["mean_ack_s"] >= 0
    assert summary["mean_resolve_s"] is None  # false alarms aren't resolved incidents
    assert summary["delivery_samples"] == 1
    assert summary["mean_api_delivery_s"] >= 0
    assert sum(p["count"] for p in data["series"]) == 1
    assert sum(map(sum, data["heatmap"]["grid"])) == 1
    assert client.get(REPORT, headers=BETA).json()["summary"]["open"] == 1


def test_empty_report_and_range_validation(client):
    data = client.get(REPORT, headers=ACME).json()
    assert data["summary"]["total"] == 0
    assert data["summary"]["false_alarm_rate"] is None
    assert data["summary"]["mean_api_delivery_s"] is None
    assert data["series"] == []
    assert client.get(REPORT).status_code == 401
    assert (
        client.get(
            REPORT, headers=ACME, params={"from": "2026-12-03", "to": "2026-12-02"}
        ).status_code
        == 422
    )
    assert (
        client.get(
            REPORT, headers=ACME, params={"from": "2024-01-01", "to": "2026-01-01"}
        ).status_code
        == 422
    )
    assert (
        client.get(REPORT, headers=ACME, params={"bucket": "minute"}).status_code == 422
    )
    assert (
        client.get(REPORT, headers=ACME, params={"group_by": "$tenant_id"}).status_code
        == 422
    )


def test_utc_buckets_and_half_open_time_window(client, mongo_url):
    a, b = create(client), create(client)
    monday = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)

    async def dates():
        client = avmongo.connect(mongo_url)
        try:
            collection = client["av_test"][ALERTS]
            await collection.update_one(
                {"alert_id": a["alert_id"]}, {"$set": {"created_at": monday}}
            )
            await collection.update_one(
                {"alert_id": b["alert_id"]},
                {"$set": {"created_at": monday + timedelta(hours=1)}},
            )
        finally:
            await client.close()

    anyio.run(dates)
    data = client.get(
        REPORT,
        headers=ACME,
        params={
            "from": monday.isoformat(),
            "to": (monday + timedelta(hours=1)).isoformat(),
            "bucket": "hour",
            "group_by": "severity",
        },
    ).json()
    assert data["summary"]["total"] == 1
    assert data["series"] == [
        {"ts": "2026-11-30T23:00:00Z", "group": "high", "count": 1}
    ]
    assert data["heatmap"]["grid"][0][23] == 1


def test_export_is_complete_scoped_and_does_not_evaluate_formulas(client, mongo_url):
    a = create(client, description='=HYPERLINK("https://example.com")')
    create(client, BETA, "veh-01")

    async def bulk():
        mongo = avmongo.connect(mongo_url)
        try:
            collection = mongo["av_test"][ALERTS]
            template = await collection.find_one({"alert_id": a["alert_id"]})
            await collection.insert_many(
                [
                    {**template, "_id": f"t-acme:extra-{i}", "alert_id": f"extra-{i}"}
                    for i in range(505)
                ]
            )
        finally:
            await mongo.close()

    anyio.run(bulk)
    response = client.get(REPORT + ".csv", headers=ACME)
    assert response.status_code == 200
    rows = list(csv.DictReader(io.StringIO(response.text)))
    assert len(rows) == 506  # greater than the regular alert-list cap
    assert {row["vehicle_id"] for row in rows} == {"veh-07"}
    assert all(row["description"].startswith("'=") for row in rows)
    assert client.get(REPORT, headers=ACME).json()["summary"]["total"] == 506
    dashboard = client.get("/api/v1/dashboard/summary", headers=ACME).json()
    assert (
        next(t for t in dashboard["tiles"] if t["key"] == "open_alerts")["value"] == 506
    )
    assert len(dashboard["recent_alerts"]) == 20
    assert client.get(REPORT + ".csv").status_code == 401


def test_history_versions_retries_and_legacy_documents(client, mongo_url):
    alert = create(client)
    path = f"/api/v1/alerts/{alert['alert_id']}"
    assert alert["version"] == 1
    ack = client.patch(
        path,
        headers=ACME,
        json={"status": "ACKNOWLEDGED", "version": 1, "note": "Reviewed impact"},
    ).json()
    assert ack["version"] == 2
    assert ack["history"][-1]["note"] == "Reviewed impact"
    assert (
        client.patch(
            path, headers=ACME, json={"status": "RESOLVED", "version": 1}
        ).status_code
        == 409
    )
    repeat = client.patch(
        path, headers=ACME, json={"status": "ACKNOWLEDGED", "version": 2}
    ).json()
    assert repeat == ack
    assert (
        client.patch(
            path, headers=BETA, json={"status": "RESOLVED", "version": 2}
        ).status_code
        == 404
    )

    async def legacy():
        mongo = avmongo.connect(mongo_url)
        try:
            await mongo["av_test"][ALERTS].update_one(
                {"alert_id": alert["alert_id"]},
                {"$unset": {"version": "", "history": "", "ack_at": ""}},
            )
        finally:
            await mongo.close()

    anyio.run(legacy)
    result = client.patch(
        path, headers=ACME, json={"status": "RESOLVED", "version": 0}
    ).json()
    assert result["version"] == 1
    assert result["resolved_at"]
    assert len(result["history"]) == 1


def test_system_health_uses_tenant_inventory_and_actual_probes(client):
    create(client)
    acme = client.get("/api/v1/system/health", headers=ACME)
    assert acme.status_code == 200
    data = acme.json()
    assert data["checks"] == {"postgres": "ok", "mongo": "ok"}
    assert data["usage"]["vehicles"] == 3
    inventory_count = sum(
        len(
            client.get(
                f"/api/v1/vehicles/{v['vehicle_id']}/devices",
                headers={**ACME, "X-User-Role": "staff"},
            ).json()["devices"]
        )
        for v in client.get("/api/v1/vehicles", headers=ACME).json()["vehicles"]
    )
    assert data["usage"]["sensors"] == inventory_count
    assert data["api"]["samples"] >= 1
    beta = client.get("/api/v1/system/health", headers=BETA).json()
    assert beta["usage"]["vehicles"] == 1
    assert beta["usage"]["sensors"] == 4
    assert beta["api"]["samples"] == 0
    assert client.get("/api/v1/system/health").status_code == 401


def test_report_pages_and_assets_are_served_from_the_team_api(client):
    for path in [
        "/",
        "/dashboard",
        "/devices",
        "/alerts",
        "/alert-simulator",
        "/statistics",
        "/system-health",
    ]:
        response = client.get(path)
        assert response.status_code == 200
        assert "/assets/navigation.js" in response.text
    for path in ["/assets/navigation.js", "/assets/report.css"]:
        assert client.get(path).status_code == 200


def test_collision_command_sensor_sync_and_reporting_share_one_platform(
    client, pg_url, mongo_url
):
    """Exercise the four components against real DBs and the simulated vehicle."""
    event_id = uuid.uuid4().hex

    async def ingest():
        engine = create_async_engine(pg_url("av_app"))
        mongo = avmongo.connect(mongo_url)
        try:
            worker = IngestWorker(engine, mongo["av_test"])
            for channel, data in [
                ("heartbeat", {}),
                ("event", {"type": "collision", "severity": "high"}),
            ]:
                message = Envelope(
                    msg_id=event_id if channel == "event" else uuid.uuid4().hex,
                    tenant_id="t-acme",
                    vehicle_id="veh-07",
                    run_id="integration-run",
                    ts=datetime.now(UTC),
                    channel=channel,
                    data=data,
                )
                assert await worker.handle(message.to_message()) == channel
        finally:
            await engine.dispose()
            await mongo.close()

    anyio.run(ingest)
    feed = client.get("/api/v1/dashboard/summary", headers=ACME).json()["recent_alerts"]
    assert [a["alert_id"] for a in feed] == [event_id]
    command = client.post(
        "/internal/v1/vehicles/veh-07/commands",
        headers=ACME,
        json={"command": "PULL_OVER", "alert_id": event_id},
    )
    assert command.status_code == 202
    staff = {**ACME, "X-User-Role": "staff"}
    config = client.put(
        "/api/v1/vehicles/veh-07/config?device_id=veh-07-microphone",
        headers=staff,
        json={"gain_db": 7.0},
    )
    assert config.status_code == 200

    async def respond():
        engine = create_async_engine(pg_url("av_app"))
        mongo = avmongo.connect(mongo_url)
        try:
            queue = InProcessQueue()
            sim = Simulator(queue, "integration-run")
            sim.running.add("veh-07")
            assert await sim.deliver_command(
                "t-acme", "veh-07", command.json()["command_id"], "PULL_OVER"
            )
            assert (
                await IngestWorker(engine, mongo["av_test"]).handle(
                    await queue.receive()
                )
                == "cmd-ack"
            )
            await SensorAgent(engine, sim, ["t-acme"]).poll_once()
        finally:
            await engine.dispose()
            await mongo.close()

    anyio.run(respond)
    commands = client.get("/internal/v1/vehicles/veh-07/commands", headers=ACME).json()[
        "commands"
    ]
    assert commands[0]["status"] == "ACKED"
    device = next(
        d
        for d in client.get("/api/v1/vehicles/veh-07/devices", headers=staff).json()[
            "devices"
        ]
        if d["device_id"] == "veh-07-microphone"
    )
    assert device["reported_config"]["gain_db"] == 7.0
    assert device["sync_status"] == "SYNCHRONIZED"
    assert (
        client.patch(
            f"/api/v1/alerts/{event_id}",
            headers=ACME,
            json={"status": "RESOLVED", "note": "Vehicle stopped"},
        ).status_code
        == 200
    )
    assert not client.get("/api/v1/dashboard/summary", headers=ACME).json()[
        "recent_alerts"
    ]
    assert client.get(REPORT, headers=ACME).json()["summary"]["closed"] == 1
    assert client.get(REPORT, headers=BETA).json()["summary"]["total"] == 0
    assert event_id in client.get(REPORT + ".csv", headers=ACME).text

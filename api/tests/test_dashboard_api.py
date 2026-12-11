"""Dashboard summary and map: status tiles, the open-alert feed, vehicle positions."""

from datetime import UTC, datetime, timedelta

import anyio
import pytest

from app.routes.dashboard import age_text, online_level, unacknowledged_level
from avdata import mongo as avmongo
from avdata.mongo import ALERTS, TenantDocuments

ACME = {"X-Tenant-Id": "t-acme"}
BETA = {"X-Tenant-Id": "t-beta"}
SUMMARY = "/api/v1/dashboard/summary"
MAP = "/api/v1/dashboard/map"


@pytest.fixture(autouse=True)
def clean_alerts(seeded, mongo_url):
    async def _clear() -> None:
        client = avmongo.connect(mongo_url)
        try:
            await client["av_test"][ALERTS].delete_many({})
        finally:
            await client.close()

    anyio.run(_clear)


def tiles(client, headers=ACME) -> dict[str, dict]:
    response = client.get(SUMMARY, headers=headers)
    assert response.status_code == 200
    return {tile["key"]: tile for tile in response.json()["tiles"]}


def raise_alert(client, vehicle_id="veh-07", severity="high", headers=ACME) -> str:
    response = client.post(
        "/api/v1/alerts",
        headers=headers,
        json={
            "vehicle_id": vehicle_id,
            "alert_type": "Collision Detected",
            "severity": severity,
        },
    )
    assert response.status_code == 201
    return response.json()["alert_id"]


def set_status(client, alert_id: str, status: str, headers=ACME) -> None:
    response = client.patch(
        f"/api/v1/alerts/{alert_id}", headers=headers, json={"status": status}
    )
    assert response.status_code == 200


def test_summary_requires_tenant_header(client):
    assert client.get(SUMMARY).status_code == 401


def test_vehicle_tile_counts_each_connectivity_status(client):
    # t-acme: veh-07 online, veh-09 stale, veh-12 never connected.
    acme = tiles(client)["vehicles_online"]
    assert (acme["value"], acme["total"]) == (1, 3)
    assert acme["detail"] == "1 stale · 1 offline"
    assert acme["level"] == "critical"

    # t-beta: veh-01 disconnected.
    beta = tiles(client, BETA)["vehicles_online"]
    assert (beta["value"], beta["total"]) == (0, 1)


def test_alert_tiles_follow_an_alert_from_raised_to_resolved(client):
    empty = tiles(client)
    assert empty["open_alerts"]["value"] == 0
    assert empty["high_unacknowledged"]["level"] == "good"
    assert empty["high_unacknowledged"]["detail"] == "none waiting"
    assert empty["mean_time_to_resolve_s"]["value"] is None

    high = raise_alert(client, "veh-07", "high")
    raise_alert(client, "veh-09", "medium")
    raised = tiles(client)
    assert raised["open_alerts"]["value"] == 2
    assert raised["open_alerts"]["detail"] == "2 raised in the last 24 h"
    assert raised["high_unacknowledged"]["value"] == 1
    assert raised["high_unacknowledged"]["level"] == "warning"

    set_status(client, high, "ACKNOWLEDGED")
    acknowledged = tiles(client)
    assert acknowledged["open_alerts"]["value"] == 2
    assert acknowledged["high_unacknowledged"]["value"] == 0
    assert acknowledged["high_unacknowledged"]["level"] == "good"

    set_status(client, high, "RESOLVED")
    resolved = tiles(client)
    assert resolved["open_alerts"]["value"] == 1
    assert resolved["open_alerts"]["detail"] == "2 raised in the last 24 h"
    assert resolved["mean_time_to_resolve_s"]["value"] >= 0
    assert resolved["mean_time_to_resolve_s"]["detail"] == "1 closed in the last 24 h"


def test_high_alert_left_unacknowledged_turns_critical(client, mongo_url):
    async def raise_five_minutes_ago() -> None:
        mongo = avmongo.connect(mongo_url)
        try:
            await TenantDocuments(mongo["av_test"], "t-acme").create_alert(
                vehicle_id="veh-07",
                alert_type="Collision Detected",
                severity="high",
                created_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        finally:
            await mongo.close()

    anyio.run(raise_five_minutes_ago)
    tile = tiles(client)["high_unacknowledged"]
    assert tile["value"] == 1
    assert tile["level"] == "critical"
    assert tile["detail"] == "oldest 5 min"


def test_feed_lists_open_alerts_newest_first(client):
    first = raise_alert(client, "veh-07")
    second = raise_alert(client, "veh-09")
    closed = raise_alert(client, "veh-12")
    set_status(client, closed, "FALSE_ALARM")

    feed = client.get(SUMMARY, headers=ACME).json()["recent_alerts"]
    assert [alert["alert_id"] for alert in feed] == [second, first]


def test_summary_only_counts_the_callers_tenant(client):
    raise_alert(client, "veh-07")
    body = client.get(SUMMARY, headers=BETA).json()
    assert body["tenant_id"] == "t-beta"
    assert body["recent_alerts"] == []
    beta = {tile["key"]: tile for tile in body["tiles"]}
    assert beta["open_alerts"]["value"] == 0
    assert beta["open_alerts"]["detail"] == "0 raised in the last 24 h"


def markers(client, headers=ACME) -> dict[str, dict]:
    response = client.get(MAP, headers=headers)
    assert response.status_code == 200
    return {v["vehicle_id"]: v for v in response.json()["vehicles"]}


def test_map_requires_tenant_header(client):
    assert client.get(MAP).status_code == 401


def test_map_shows_each_vehicles_latest_position_and_status(client, recent):
    fleet = markers(client)
    assert list(fleet) == ["veh-07", "veh-09", "veh-12"]

    # The seeded telemetry for veh-07 ends 9 s after `recent`, at 9 km/h.
    van = fleet["veh-07"]
    assert (van["x"], van["y"], van["speed_kmh"]) == (1.0, 2.0, 9.0)
    assert datetime.fromisoformat(van["position_at"]) == recent + timedelta(seconds=9)
    assert van["status"] == "ONLINE"

    # A vehicle that has sent no telemetry is listed without a position.
    shuttle = fleet["veh-12"]
    assert (shuttle["x"], shuttle["y"], shuttle["position_at"]) == (None, None, None)
    assert shuttle["status"] == "NEVER_CONNECTED"


def test_map_marks_each_vehicle_with_its_worst_open_alert(client):
    raise_alert(client, "veh-07", "medium")
    high = raise_alert(client, "veh-07", "high")
    raise_alert(client, "veh-09", "low")
    fleet = markers(client)
    assert fleet["veh-07"]["open_severity"] == "high"
    assert fleet["veh-09"]["open_severity"] == "low"
    assert fleet["veh-12"]["open_severity"] is None

    set_status(client, high, "RESOLVED")
    assert markers(client)["veh-07"]["open_severity"] == "medium"


def test_map_only_shows_the_callers_tenant(client):
    raise_alert(client, "veh-07", "high")
    fleet = markers(client, BETA)
    assert list(fleet) == ["veh-01"]
    assert fleet["veh-01"]["open_severity"] is None
    assert fleet["veh-01"]["x"] is None


def test_dashboard_page_is_served_and_linked_from_the_other_pages(client):
    page = client.get("/dashboard")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "Fleet Dashboard" in page.text
    assert SUMMARY in page.text
    assert MAP in page.text
    # The shared header holds the links, so a page that loads it links here.
    assert '"/dashboard"' in client.get("/assets/shell.js").text
    for path in ("/", "/alerts", "/alert-simulator", "/devices"):
        assert "/assets/shell.js" in client.get(path).text


def test_online_level_thresholds():
    assert online_level(0, 0) == "neutral"
    assert online_level(19, 20) == "good"
    assert online_level(16, 20) == "warning"
    assert online_level(15, 20) == "critical"


def test_unacknowledged_level_thresholds():
    assert unacknowledged_level(0, 0) == "good"
    assert unacknowledged_level(1, 60) == "warning"
    assert unacknowledged_level(1, 61) == "critical"


def test_age_text_picks_a_readable_unit():
    assert age_text(0) == "0 s"
    assert age_text(59) == "59 s"
    assert age_text(60) == "1 min"
    assert age_text(15756) == "4 h"
    assert age_text(200000) == "2 d"

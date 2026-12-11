"""Sign-in: demo users, tokens, tenant from the token, and role permissions."""

import pytest
from fastapi.testclient import TestClient

from app.auth import (
    DEMO_USERS,
    PAGES,
    PERMISSIONS,
    ROLE_LABELS,
    TOKEN_TTL_S,
    USERS_BY_EMAIL,
    issue_token,
    read_token,
    required_permission,
)
from app.main import app

ACME = {"X-Tenant-Id": "t-acme"}
KEY = b"test-key"


def sign_in(client, email: str) -> dict[str, str]:
    """Sign in as a demo user and return the header that carries the token."""
    response = client.post("/api/v1/auth/login", json={"email": email})
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['token']}"}


def vehicle_ids(response) -> list[str]:
    assert response.status_code == 200
    return [v["vehicle_id"] for v in response.json()["vehicles"]]


@pytest.fixture
def required_client(seeded, monkeypatch, pg_url):
    """The API with sign-in made mandatory."""
    monkeypatch.setenv("APP_DATABASE_URL", pg_url("av_app"))
    monkeypatch.setenv("MONGO_DB", "av_test")
    monkeypatch.setenv("AUTH_REQUIRED", "true")
    with TestClient(app) as test_client:
        yield test_client


def test_sign_in_page_lists_the_demo_users(client):
    page = client.get("/login")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "/api/v1/auth/login" in page.text

    body = client.get("/api/v1/auth/users").json()
    assert body["required"] is False
    roles = {user["email"]: user["role"] for user in body["users"]}
    assert roles["operator@example.com"] == "fleet_operator"
    assert roles["owner@example.com"] == "vehicle_owner"
    # A service account has no pages to open, so it isn't offered.
    assert "edge-agent@example.com" not in roles


def test_every_page_loads_the_sign_in_script_before_its_own(client):
    assert "Authorization" in client.get("/assets/auth.js").text
    for path in PAGES:
        page = client.get(path).text
        assert page.index("/assets/auth.js") < page.index("/assets/navigation.js")


def test_signing_in_returns_a_token_and_the_users_profile(client):
    response = client.post("/api/v1/auth/login", json={"email": "support@example.com"})
    assert response.status_code == 200
    user = response.json()["user"]
    assert (user["name"], user["role_label"]) == ("Mei Chen", "Support staff")
    assert user["tenant_id"] == "t-acme"
    assert "alerts:act" in user["permissions"]
    assert "commands:send" not in user["permissions"]
    assert user["pages"] == ["/dashboard", "/", "/alerts", "/devices", "/statistics"]

    token = {"Authorization": f"Bearer {response.json()['token']}"}
    assert client.get("/api/v1/auth/me", headers=token).json() == user


def test_unknown_user_and_missing_token_are_refused(client):
    unknown = client.post("/api/v1/auth/login", json={"email": "nobody@example.com"})
    assert unknown.status_code == 401
    assert client.get("/api/v1/auth/me").status_code == 401


def test_altered_or_expired_token_is_refused(client):
    token = sign_in(client, "operator@example.com")["Authorization"]
    altered = {"Authorization": token[:-1] + ("0" if token[-1] != "0" else "1")}
    assert client.get("/api/v1/vehicles", headers=altered).status_code == 401
    not_bearer = {"Authorization": token.replace("Bearer", "Basic")}
    assert client.get("/api/v1/vehicles", headers=not_bearer).status_code == 401

    operator = USERS_BY_EMAIL["operator@example.com"]
    issued = issue_token(KEY, operator, now=1000.0)
    assert read_token(KEY, issued, now=1000.0 + TOKEN_TTL_S - 1) == operator
    assert read_token(KEY, issued, now=1000.0 + TOKEN_TTL_S + 1) is None
    assert read_token(b"another-key", issued, now=1000.0) is None
    assert read_token(KEY, "not-a-token") is None


def test_the_token_decides_the_tenant(client):
    operator = sign_in(client, "operator@example.com")
    assert vehicle_ids(client.get("/api/v1/vehicles", headers=operator)) == [
        "veh-07",
        "veh-09",
        "veh-12",
    ]
    beta_operator = sign_in(client, "operator2@example.com")
    assert vehicle_ids(client.get("/api/v1/vehicles", headers=beta_operator)) == [
        "veh-01"
    ]


def test_only_a_platform_admin_can_open_another_tenant(client):
    other = {"X-Tenant-Id": "t-beta"}
    operator = sign_in(client, "operator@example.com")
    refused = client.get("/api/v1/vehicles", headers={**operator, **other})
    assert refused.status_code == 403

    admin = sign_in(client, "admin@example.com")
    assert vehicle_ids(client.get("/api/v1/vehicles", headers={**admin, **other})) == [
        "veh-01"
    ]


def test_each_role_is_limited_to_what_it_may_do(client):
    alert = {
        "vehicle_id": "veh-07",
        "alert_type": "Collision Detected",
        "severity": "high",
    }
    operator = sign_in(client, "operator@example.com")
    created = client.post("/api/v1/alerts", headers=operator, json=alert)
    assert created.status_code == 201
    alert_url = f"/api/v1/alerts/{created.json()['alert_id']}"
    acknowledge = {"status": "ACKNOWLEDGED"}
    command_url = "/internal/v1/vehicles/veh-07/commands"
    pull_over = {"command": "PULL_OVER"}

    # A vehicle owner can look, but not respond.
    owner = sign_in(client, "owner@example.com")
    assert client.get("/api/v1/alerts", headers=owner).status_code == 200
    assert client.get("/api/v1/dashboard/summary", headers=owner).status_code == 200
    assert client.patch(alert_url, headers=owner, json=acknowledge).status_code == 403
    assert client.post(command_url, headers=owner, json=pull_over).status_code == 403
    assert client.post("/api/v1/alerts", headers=owner, json=alert).status_code == 403
    assert client.get("/api/v1/stats/alerts", headers=owner).status_code == 403
    sensor = {"device_id": "x-mic", "device_type": "microphone", "model": "Test"}
    staff = {**owner, "X-User-Role": "staff"}  # the demo header can't raise a role
    refused = client.post("/api/v1/vehicles/veh-07/devices", headers=staff, json=sensor)
    assert refused.status_code == 403

    # Support staff handle alerts, but don't command vehicles or export data.
    support = sign_in(client, "support@example.com")
    assert client.patch(alert_url, headers=support, json=acknowledge).status_code == 200
    assert client.post(command_url, headers=support, json=pull_over).status_code == 403
    assert client.get("/api/v1/stats/alerts", headers=support).status_code == 200
    assert client.get("/api/v1/stats/alerts.csv", headers=support).status_code == 403

    # A fleet operator commands vehicles, but system health is for admins.
    assert client.post(command_url, headers=operator, json=pull_over).status_code == 202
    assert client.get("/api/v1/system/health", headers=operator).status_code == 403
    admin = sign_in(client, "admin@example.com")
    assert client.get("/api/v1/system/health", headers=admin).status_code == 200
    assert client.patch(alert_url, headers=admin, json=acknowledge).status_code == 403

    # The edge agent only sends vehicle data.
    agent = sign_in(client, "edge-agent@example.com")
    assert client.get("/api/v1/vehicles", headers=agent).status_code == 403

    client.patch(alert_url, headers=operator, json={"status": "RESOLVED"})


def test_signed_out_callers_still_use_the_tenant_header_by_default(client):
    assert vehicle_ids(client.get("/api/v1/vehicles", headers=ACME)) == [
        "veh-07",
        "veh-09",
        "veh-12",
    ]
    assert client.get("/api/v1/vehicles").status_code == 401


def test_when_sign_in_is_required_the_tenant_header_alone_is_refused(required_client):
    client = required_client
    refused = client.get("/api/v1/vehicles", headers=ACME)
    assert refused.status_code == 401
    assert refused.json()["detail"] == "sign-in is required"
    assert client.get("/api/v1/dashboard/summary", headers=ACME).status_code == 401

    # Pages, health checks, and the sign-in calls themselves stay open.
    assert client.get("/dashboard").status_code == 200
    assert client.get("/login").status_code == 200
    assert client.get("/health").status_code == 200
    assert client.get("/api/v1/auth/users").json()["required"] is True

    operator = sign_in(client, "operator@example.com")
    assert vehicle_ids(client.get("/api/v1/vehicles", headers=operator)) == [
        "veh-07",
        "veh-09",
        "veh-12",
    ]


def test_permission_rules_cover_reads_changes_and_unlisted_routes():
    assert required_permission("GET", "/api/v1/vehicles") == "fleet:read"
    assert required_permission("GET", "/api/v1/alerts/types") == "alerts:read"
    assert required_permission("PATCH", "/api/v1/alerts/abc") == "alerts:act"
    assert required_permission("PUT", "/api/v1/alerts/preferences") == "alerts:act"
    assert required_permission("GET", "/api/v1/stats/alerts.csv") == "stats:export"
    assert required_permission("PUT", "/api/v1/vehicles/v/config") == "devices:write"
    assert (
        required_permission("POST", "/internal/v1/vehicles/v/commands")
        == "commands:send"
    )
    assert (
        required_permission("POST", "/internal/v1/vehicles/v/commands/c/ack")
        == "ingest:write"
    )
    assert required_permission("POST", "/internal/v1/ingest") == "ingest:write"
    assert required_permission("PUT", "/api/v1/media/upload") == "ingest:write"
    assert (
        required_permission("GET", "/internal/v1/vehicles/v/commands")
        == "commands:read"
    )
    # A change no rule names is refused for every role.
    unlisted = required_permission("DELETE", "/api/v1/vehicles/v")
    assert all(unlisted not in granted for granted in PERMISSIONS.values())


def test_every_demo_user_has_a_known_role():
    for user in DEMO_USERS:
        assert user.role in PERMISSIONS
        assert user.role in ROLE_LABELS
        assert user.tenant_id in {"t-acme", "t-beta"}


def test_a_vehicle_owner_sees_only_their_own_vehicle(client):
    """The demo owner owns veh-07. veh-09 belongs to the same tenant."""
    operator = sign_in(client, "operator@example.com")
    owner = sign_in(client, "owner@example.com")

    def raise_alert(vehicle_id: str) -> str:
        body = {
            "vehicle_id": vehicle_id,
            "alert_type": "Low Battery",
            "severity": "medium",
        }
        response = client.post("/api/v1/alerts", headers=operator, json=body)
        assert response.status_code == 201
        return response.json()["alert_id"]

    own, other = raise_alert("veh-07"), raise_alert("veh-09")
    try:
        assert vehicle_ids(client.get("/api/v1/vehicles", headers=owner)) == ["veh-07"]

        summary = client.get("/api/v1/dashboard/summary", headers=owner).json()
        tiles = {tile["key"]: tile for tile in summary["tiles"]}
        assert tiles["vehicles_online"]["total"] == 1
        assert {a["vehicle_id"] for a in summary["recent_alerts"]} == {"veh-07"}
        fleet_map = client.get("/api/v1/dashboard/map", headers=owner).json()
        assert [v["vehicle_id"] for v in fleet_map["vehicles"]] == ["veh-07"]

        alerts = client.get("/api/v1/alerts", headers=owner).json()["alerts"]
        assert own in {a["alert_id"] for a in alerts}
        assert {a["vehicle_id"] for a in alerts} == {"veh-07"}
        assert client.get(f"/api/v1/alerts/{own}", headers=owner).status_code == 200
        assert client.get(f"/api/v1/alerts/{other}", headers=owner).status_code == 404

        events = client.get("/api/v1/events", headers=owner).json()["events"]
        assert events and {e["vehicle_id"] for e in events} == {"veh-07"}

        # Naming another vehicle looks the same as naming one that doesn't exist.
        as_owner = {**owner, "X-User-Role": "owner"}
        for url in (
            "/api/v1/telemetry?vehicle_id={v}",
            "/api/v1/events?vehicle_id={v}",
            "/api/v1/alerts?vehicle_id={v}",
            "/api/v1/vehicles/{v}/devices",
            "/api/v1/vehicles/{v}/connectivity",
            "/internal/v1/vehicles/{v}/commands",
            "/api/v1/media/download-url?key=t-acme/run-demo/{v}/camera/frame-0001.svg",
        ):
            mine = client.get(url.format(v="veh-07"), headers=as_owner)
            theirs = client.get(url.format(v="veh-09"), headers=as_owner)
            assert (mine.status_code, theirs.status_code) == (200, 404), url

        # Other roles still see the whole tenant.
        assert len(vehicle_ids(client.get("/api/v1/vehicles", headers=operator))) == 3
        seen = client.get("/api/v1/alerts", headers=operator).json()["alerts"]
        assert {own, other} <= {a["alert_id"] for a in seen}
        assert len(vehicle_ids(client.get("/api/v1/vehicles", headers=ACME))) == 3
    finally:
        for alert_id in (own, other):
            client.patch(
                f"/api/v1/alerts/{alert_id}",
                headers=operator,
                json={"status": "RESOLVED"},
            )

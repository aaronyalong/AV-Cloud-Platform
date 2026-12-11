"""An outside vehicle agent, such as the CARLA bridge, playing scenarios over HTTP.

The stand-in agent drives carla-01 through the same calls the bridge makes,
signed in as the edge agent. Each scenario must end as the alert staff see.
"""

import anyio
import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine

from app.main import app
from avdata import mongo as avmongo
from avdata.media import LocalMediaStore
from workers.agent import CLIPS_DIR, SCENARIOS, AgentError, ScenarioRun, VehicleClient
from workers.detection import AudioDetector
from workers.seed import seed_demo_fleet

ACME = {"X-Tenant-Id": "t-acme"}
VEHICLE = "carla-01"
SAMPLE = {
    "speed_kmh": 30.0,
    "x": 10.0,
    "y": 20.0,
    "heading_deg": 90.0,
    "throttle": 0.2,
    "brake": 0.0,
    "steer": 0.0,
}


@pytest.fixture(scope="module")
def carla_registered(seeded, pg_url, pg_conninfo):
    async def register() -> None:
        owner = create_async_engine(pg_url("av_owner"))
        await seed_demo_fleet(owner, external=True)
        await owner.dispose()

    anyio.run(register)
    yield
    # The test database is shared, and other tests expect only the demo fleet.
    with psycopg.connect(pg_conninfo("postgres")) as conn:
        for table in ("vehicle_command", "iot_device", "vehicle"):
            conn.execute(f"DELETE FROM {table} WHERE vehicle_id = '{VEHICLE}'")


@pytest.fixture
def api(carla_registered, monkeypatch, pg_url, tmp_path):
    monkeypatch.setenv("APP_DATABASE_URL", pg_url("av_app"))
    monkeypatch.setenv("MONGO_DB", "av_test")
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    with TestClient(app) as test_client:
        yield test_client


def agent(api, run_id: str, signed_in: bool = True) -> VehicleClient:
    """The agent's client, with the test API in place of the network."""

    def transport(
        method, path, *, params=None, json_body=None, body=None, headers=None
    ):
        response = api.request(
            method, path, params=params, json=json_body, content=body, headers=headers
        )
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None

    client = VehicleClient(transport, "t-acme", VEHICLE, run_id)
    if signed_in:
        client.sign_in()
    return client


def play(api, name: str, run_id: str, ticks: int = 3) -> ScenarioRun:
    """Drive for a second, then let the scenario happen."""
    run = ScenarioRun(
        agent(api, run_id), SCENARIOS[name], lead_s=1.0, log=lambda line: None
    )
    for _ in range(ticks):
        run.step()
    assert run.triggered
    return run


def run_audio_model(mongo_url, media_dir) -> None:
    """What the audio detection worker does on its next poll."""

    async def poll() -> None:
        mongo = avmongo.connect(mongo_url)
        try:
            store = LocalMediaStore(media_dir, b"test-key")
            detector = AudioDetector(mongo["av_test"], store, ["t-acme"])
            await detector.publish_models()
            await detector.poll_once()
        finally:
            await mongo.close()

    anyio.run(poll)


def alerts_for_run(api, run_id: str) -> list[dict]:
    listed = api.get("/api/v1/alerts", headers=ACME, params={"vehicle_id": VEHICLE})
    assert listed.status_code == 200
    return [a for a in listed.json()["alerts"] if a["run_id"] == run_id]


def vehicle_status(api) -> str:
    vehicles = api.get("/api/v1/vehicles", headers=ACME).json()["vehicles"]
    return next(v["status"] for v in vehicles if v["vehicle_id"] == VEHICLE)


def test_edge_agent_sign_in_covers_what_a_vehicle_does_and_nothing_else(api):
    client = agent(api, "run-token")
    assert client.heartbeat() == "heartbeat"
    key = client.upload("clip.wav", b"RIFFwavdata")
    assert key == f"t-acme/run-token/{VEHICLE}/audio/clip.wav"
    assert client.pending_commands() == []

    token = {"Authorization": f"Bearer {client.token}"}
    command_url = f"/internal/v1/vehicles/{VEHICLE}/commands"
    pull_over = {"command": "PULL_OVER"}
    assert api.get("/api/v1/alerts", headers=token).status_code == 403
    assert api.get("/api/v1/vehicles", headers=token).status_code == 403
    assert api.post(command_url, headers=token, json=pull_over).status_code == 403
    link = api.get("/api/v1/media/download-url", headers=token, params={"key": key})
    assert link.status_code == 403

    # A refusal reaches the agent as an error naming the reason.
    with pytest.raises(AgentError, match="422"):
        VehicleClient(client.transport, "t-acme", "no-such-vehicle", "r").heartbeat()


def test_agent_works_with_the_tenant_header_when_sign_in_is_optional(api):
    client = agent(api, "run-header", signed_in=False)
    assert client.heartbeat() == "heartbeat"
    assert client.pending_commands() == []


def test_a_message_delivered_twice_is_stored_once(api):
    client = agent(api, "run-agent-resend")
    message = client.message("telemetry", SAMPLE)
    assert [client.post(message), client.post(message)] == ["telemetry", "duplicate"]
    assert client.send("telemetry", SAMPLE) == "telemetry"  # a new id each time


def test_siren_scenario_becomes_an_audio_alert_with_text_and_sound(
    api, mongo_url, tmp_path
):
    run_id = "run-siren"
    play(api, "emergency-vehicle", run_id)
    assert vehicle_status(api) == "ONLINE"
    # The vehicle only uploaded a clip. The audio model says what is in it.
    assert alerts_for_run(api, run_id) == []

    run_audio_model(mongo_url, tmp_path)
    (alert,) = alerts_for_run(api, run_id)
    assert (alert["alert_type"], alert["severity"]) == (
        "Emergency Audio Detected",
        "high",
    )
    assert alert["scenario"] == "Emergency vehicle approaching"
    assert alert["source"] == "audio-detector"
    assert "heard a siren" in alert["description"]
    assert alert["confidence"] >= 0.8

    # The clip staff play back is the one the vehicle uploaded.
    key = alert["evidence"]["audio"]
    assert key == f"t-acme/{run_id}/{VEHICLE}/audio/emergency-vehicle-siren-1.wav"
    link = api.get("/api/v1/media/download-url", headers=ACME, params={"key": key})
    assert (
        api.get(link.json()["url"]).content == (CLIPS_DIR / "siren-1.wav").read_bytes()
    )


def test_collision_scenario_alert_then_pull_over_is_obeyed_and_acknowledged(api):
    run_id = "run-collision"
    run = play(api, "collision", run_id)
    (alert,) = alerts_for_run(api, run_id)
    assert (alert["alert_type"], alert["severity"]) == ("Collision Detected", "high")
    assert alert["scenario"] == "Collision at an intersection"
    assert alert["description"] == (
        "The vehicle struck a stopped car at 38 km/h and came to a halt."
    )
    assert alert["evidence"]["audio"].endswith("/audio/collision-glass_breaking-1.wav")
    assert run.drive.speed_kmh == 0.0

    command_url = f"/internal/v1/vehicles/{VEHICLE}/commands"
    sent = api.post(
        command_url,
        headers=ACME,
        json={"command": "PULL_OVER", "alert_id": alert["alert_id"]},
    )
    assert sent.status_code == 202
    run.step()
    run.step()
    assert run.commands_obeyed == ["PULL_OVER"]
    (command,) = api.get(command_url, headers=ACME).json()["commands"]
    assert (command["command_id"], command["status"]) == (
        sent.json()["command_id"],
        "ACKED",
    )

    run.finish()
    assert vehicle_status(api) == "OFFLINE"


def test_harsh_braking_scenario_raises_a_medium_alert(api):
    run_id = "run-braking"
    run = play(api, "harsh-braking", run_id, ticks=6)
    (alert,) = alerts_for_run(api, run_id)
    assert (alert["alert_type"], alert["severity"]) == ("Harsh Braking", "medium")
    assert alert["scenario"] == "Pedestrian steps out"
    assert alert["description"] == (
        "The vehicle braked hard from 45 km/h for a pedestrian."
    )
    assert alert["evidence"] is None
    assert run.drive.speed_kmh < 45.0


def test_normal_driving_raises_no_alert_and_slow_down_is_obeyed(
    api, mongo_url, tmp_path
):
    run_id = "run-normal"
    run = play(api, "normal", run_id)
    run_audio_model(mongo_url, tmp_path)
    assert alerts_for_run(api, run_id) == []

    command_url = f"/internal/v1/vehicles/{VEHICLE}/commands"
    assert (
        api.post(command_url, headers=ACME, json={"command": "SLOW_DOWN"}).status_code
        == 202
    )
    for _ in range(12):
        run.step()
    assert run.commands_obeyed == ["SLOW_DOWN"]
    assert run.drive.speed_kmh == 15.0
    newest = api.get(
        "/api/v1/telemetry", headers=ACME, params={"vehicle_id": VEHICLE}
    ).json()
    assert newest["points"][-1]["speed_kmh"] == 15.0


def test_child_left_behind_scenario_raises_an_alert_once_model_2_is_deployed(
    api, mongo_url, tmp_path
):
    """The same scenario, before and after the newer audio model is deployed."""
    deployments = "/api/v1/models/audio-hazard/deployments"
    play(api, "child-left-behind", "run-child-1")
    run_audio_model(mongo_url, tmp_path)  # 1.0 was never taught this sound
    assert alerts_for_run(api, "run-child-1") == []

    assert (
        api.post(deployments, headers=ACME, json={"version": "2.0"}).status_code == 201
    )
    play(api, "child-left-behind", "run-child-2")
    run_audio_model(mongo_url, tmp_path)
    (alert,) = alerts_for_run(api, "run-child-2")
    assert (alert["alert_type"], alert["severity"]) == (
        "Passenger Sound Detected",
        "high",
    )
    assert alert["scenario"] == "Child left in a parked vehicle"
    assert alert["model_version"] == "audio-hazard 2.0"
    assert "heard a baby crying" in alert["description"]

    assert (
        api.post(deployments, headers=ACME, json={"version": "1.0"}).status_code == 201
    )

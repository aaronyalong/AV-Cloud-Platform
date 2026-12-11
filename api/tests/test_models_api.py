"""Model deployment: the registry everyone shares, and each tenant's detections."""

import uuid
from datetime import UTC, datetime

import anyio
import pytest
from fastapi.testclient import TestClient

from app.auth import PAGES, required_permission
from app.main import app
from avdata import mongo as avmongo
from avdata.media import LocalMediaStore
from workers.audio import CLIPS_DIR
from workers.detection import AudioDetector

ACME = {"X-Tenant-Id": "t-acme"}
BETA = {"X-Tenant-Id": "t-beta"}
DEPLOYMENTS = "/api/v1/models/audio-hazard/deployments"


def detection_worker(mongo_url, media_dir, poll: bool = True) -> None:
    """What the detection worker does when it starts, and on a poll."""

    async def work() -> None:
        mongo = avmongo.connect(mongo_url)
        try:
            store = LocalMediaStore(media_dir, b"test-key")
            detector = AudioDetector(mongo["av_test"], store, ["t-acme", "t-beta"])
            await detector.publish_models()
            if poll:
                await detector.poll_once()
        finally:
            await mongo.close()

    anyio.run(work)


@pytest.fixture
def api(seeded, monkeypatch, pg_url, mongo_url, tmp_path):
    monkeypatch.setenv("APP_DATABASE_URL", pg_url("av_app"))
    monkeypatch.setenv("MONGO_DB", "av_test")
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    detection_worker(mongo_url, tmp_path, poll=False)
    with TestClient(app) as test_client:
        yield test_client
        # Leave the first version deployed for the next test.
        test_client.post(DEPLOYMENTS, headers=ACME, json={"version": "1.0"})


def sign_in(api, email: str) -> dict:
    token = api.post("/api/v1/auth/login", json={"email": email}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def audio_model(api, headers=ACME) -> dict:
    listed = api.get("/api/v1/models", headers=headers)
    assert listed.status_code == 200
    (model,) = listed.json()["models"]
    return model


def upload_clip(api, name: str, vehicle: str = "veh-07", headers=ACME) -> str:
    """A vehicle uploads a clip and reports it, saying nothing of its contents."""
    tenant = headers["X-Tenant-Id"]
    msg_id = uuid.uuid4().hex
    key = f"{tenant}/r1/{vehicle}/audio/{msg_id}.wav"
    clip = (CLIPS_DIR / f"{name}.wav").read_bytes()
    stored = api.put(
        "/api/v1/media/upload", headers=headers, params={"key": key}, content=clip
    )
    assert stored.status_code == 201
    message = {
        "msg_id": msg_id,
        "tenant_id": tenant,
        "vehicle_id": vehicle,
        "run_id": "r1",
        "ts": datetime.now(UTC).isoformat(),
        "channel": "event",
        "data": {
            "type": "audio_clip",
            "scenario": f"Test of {name}",
            "evidence": {"audio": key},
        },
    }
    assert (
        api.post("/internal/v1/ingest", headers=headers, json=message).status_code
        == 202
    )
    return msg_id


def test_registry_lists_both_versions_with_how_they_were_measured(api):
    model = audio_model(api)
    assert model["model"] == "audio-hazard"
    assert (model["deployed"]["version"], model["deployed"]["deployed_by"]) == (
        "1.0",
        "system",
    )
    first, second = model["versions"]
    assert (first["version"], first["deployed"]) == ("1.0", True)
    assert (second["version"], second["deployed"]) == ("2.0", False)
    assert [h["sound"] for h in first["hazards"]] == [
        "siren",
        "car_horn",
        "glass_breaking",
    ]
    assert second["classes"][-2:] == ["crying_baby", "dog"]
    for version in (first, second):
        metrics = version["metrics"]
        assert metrics["dataset"] == "ESC-50"
        assert metrics["test_accuracy"] >= 0.9
        assert set(metrics["precision"]) == set(version["classes"])
    # One deployment serves every tenant.
    assert audio_model(api, BETA)["deployed"] == model["deployed"]


def test_deploying_and_rolling_back_are_recorded_in_the_history(api):
    deployed = api.post(
        DEPLOYMENTS, headers=ACME, json={"version": "2.0", "note": "Trial run"}
    )
    assert deployed.status_code == 201
    body = deployed.json()
    assert (body["version"], body["previous_version"], body["note"]) == (
        "2.0",
        "1.0",
        "Trial run",
    )
    assert body["deployed_by"] == "signed-out demo user"

    model = audio_model(api)
    assert model["deployed"]["version"] == "2.0"
    assert [v["deployed"] for v in model["versions"]] == [False, True]

    again = api.post(DEPLOYMENTS, headers=ACME, json={"version": "2.0"})
    assert again.status_code == 409
    assert (
        api.post(DEPLOYMENTS, headers=ACME, json={"version": "3.0"}).status_code == 404
    )
    unknown = api.post(
        "/api/v1/models/no-such-model/deployments",
        headers=ACME,
        json={"version": "1.0"},
    )
    assert unknown.status_code == 404

    assert (
        api.post(DEPLOYMENTS, headers=ACME, json={"version": "1.0"}).status_code == 201
    )
    history = audio_model(api)["deployments"]
    assert [(d["previous_version"], d["version"]) for d in history[:3]] == [
        ("2.0", "1.0"),
        ("1.0", "2.0"),
        (None, "1.0"),
    ]
    health = api.get("/api/v1/system/health", headers=ACME).json()
    assert health["integrations"]["audio_inference"] == "audio-hazard 1.0 deployed"


def test_only_ai_engineers_and_platform_admins_deploy(api):
    upgrade = {"version": "2.0"}
    operator = sign_in(api, "operator@example.com")
    assert api.get("/api/v1/models", headers=operator).json()["can_deploy"] is False
    assert api.post(DEPLOYMENTS, headers=operator, json=upgrade).status_code == 403
    for email in ("owner@example.com", "support@example.com", "edge-agent@example.com"):
        outsider = sign_in(api, email)
        assert api.get("/api/v1/models", headers=outsider).status_code == 403
        assert api.post(DEPLOYMENTS, headers=outsider, json=upgrade).status_code == 403

    engineer = sign_in(api, "ai@example.com")
    assert api.get("/api/v1/models", headers=engineer).json()["can_deploy"] is True
    deployed = api.post(DEPLOYMENTS, headers=engineer, json=upgrade)
    assert deployed.status_code == 201
    assert deployed.json()["deployed_by"] == "ai@example.com"
    admin = sign_in(api, "admin@example.com")
    assert (
        api.post(DEPLOYMENTS, headers=admin, json={"version": "1.0"}).status_code == 201
    )

    assert required_permission("GET", "/api/v1/models/detections") == "models:read"
    assert required_permission("POST", DEPLOYMENTS) == "models:deploy"
    assert PAGES["/models"] == "models:read"
    assert api.get("/models").status_code == 200


def test_detections_show_what_each_version_heard_for_one_tenant(
    api, mongo_url, tmp_path
):
    siren = upload_clip(api, "siren-1")
    quiet = upload_clip(api, "background-1", vehicle="veh-09")
    baby_before = upload_clip(api, "crying_baby-1", vehicle="veh-09")
    detection_worker(mongo_url, tmp_path)

    assert (
        api.post(DEPLOYMENTS, headers=ACME, json={"version": "2.0"}).status_code == 201
    )
    baby_after = upload_clip(api, "crying_baby-1", vehicle="veh-09")
    detection_worker(mongo_url, tmp_path)

    body = api.get("/api/v1/models/detections", headers=ACME).json()
    assert body["by_version"] == [
        {"version": "1.0", "clips": 3, "hazards": 2, "alerts": 1},
        {"version": "2.0", "clips": 1, "hazards": 1, "alerts": 1},
    ]
    recent = {d["event_id"]: d for d in body["recent"]}
    assert body["recent"][0]["event_id"] == baby_after  # newest first
    assert (recent[siren]["label"], recent[siren]["alert_raised"]) == ("siren", True)
    assert recent[siren]["confidence"] >= 0.8
    assert recent[siren]["scenario"] == "Test of siren-1"
    assert (recent[quiet]["label"], recent[quiet]["alert_raised"]) == (
        "background",
        False,
    )
    # The same clip: 1.0 mishears it without alerting, 2.0 names it and alerts.
    assert recent[baby_before]["model_version"] == "1.0"
    assert recent[baby_before]["alert_raised"] is False
    assert (
        recent[baby_after]["label"],
        recent[baby_after]["model_version"],
        recent[baby_after]["alert_raised"],
    ) == ("crying_baby", "2.0", True)

    # The clip plays through the same signed links as alert evidence.
    link = api.get(
        "/api/v1/media/download-url",
        headers=ACME,
        params={"key": recent[siren]["audio"]},
    )
    assert api.get(link.json()["url"]).status_code == 200

    # Another tenant shares the model but sees none of these detections.
    other = api.get("/api/v1/models/detections", headers=BETA).json()
    assert (other["by_version"], other["recent"]) == ([], [])
    assert (
        api.get("/api/v1/models/detections", headers=ACME, params={"limit": 2}).json()[
            "recent"
        ][1]["event_id"]
        == baby_before
    )

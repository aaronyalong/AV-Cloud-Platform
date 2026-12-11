"""The sound classifier, and the worker that turns uploaded clips into alerts."""

import uuid
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from avdata.media import LocalMediaStore
from avdata.messages import Envelope
from avdata.models import AlreadyDeployed, UnknownModelVersion
from avdata.mongo import TenantDocuments
from workers.audio import (
    BACKGROUND,
    CLIPS_DIR,
    MODEL_NAME,
    SAMPLE_RATE,
    AudioError,
    available_versions,
    clip_features,
    load_model,
    read_wav,
    resample,
    write_wav,
)
from workers.detection import ALERT_FOR_SOUND, MIN_CONFIDENCE, AudioDetector
from workers.queue import InProcessQueue
from workers.simulator import AUDIO_PLAYLIST, Simulator

T0 = datetime(2026, 11, 11, 20, 0, 0, tzinfo=UTC)


def clip(name: str) -> bytes:
    return (CLIPS_DIR / f"{name}.wav").read_bytes()


def tone(hz: float, rate: int, seconds: float = 1.0) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    return (0.5 * np.sin(2 * np.pi * hz * t)).astype(np.float32)


# ---- The model


def test_there_are_two_versions_and_the_second_hears_more():
    assert available_versions() == ["1.0", "2.0"]
    first, second = load_model("1.0"), load_model("2.0")
    assert first.classes == (BACKGROUND, "siren", "car_horn", "glass_breaking")
    assert second.classes == (*first.classes, "crying_baby", "dog")
    assert load_model().version == "1.0"  # what a fresh installation deploys
    # Every sound a version can name raises an alert, except background.
    assert set(second.classes) - {BACKGROUND} == set(ALERT_FOR_SOUND)


@pytest.mark.parametrize("version", ["1.0", "2.0"])
def test_each_version_recognises_the_demo_clips_of_the_sounds_it_was_taught(version):
    """The demo clips come from the dataset fold no version was trained on."""
    model = load_model(version)
    taught = 0
    for path in sorted(CLIPS_DIR.glob("*.wav")):
        sound = path.stem.rsplit("-", 1)[0]
        label, confidence = model.classify(path.read_bytes())
        if sound in model.classes:
            taught += 1
            assert label == sound, path.stem
            assert confidence >= 0.8, path.stem
        else:
            # A sound it was never taught must not raise an alert in the demo.
            assert label == BACKGROUND or confidence < MIN_CONFIDENCE, path.stem
    assert taught >= 2 * (len(model.classes) - 1) + 3
    assert {name.rsplit("-", 1)[0] for name in AUDIO_PLAYLIST} <= set(model.classes)


@pytest.mark.parametrize("version", ["1.0", "2.0"])
def test_each_version_records_how_it_was_measured(version):
    model = load_model(version)
    metrics = model.metrics
    assert model.description
    assert metrics["dataset"] == "ESC-50"
    assert metrics["test_accuracy"] >= 0.9
    assert metrics["cross_validation_accuracy"] >= 0.85
    assert set(metrics["recall"]) == set(metrics["precision"]) == set(model.classes)


def test_features_describe_a_clip_with_120_numbers():
    samples, rate = read_wav(clip("siren-1"))
    features = clip_features(samples, rate)
    assert features.shape == (120,)
    assert np.array_equal(features, clip_features(samples, rate))
    # A silent clip has nothing to describe.
    assert not clip_features(np.zeros(SAMPLE_RATE, dtype=np.float32), SAMPLE_RATE).any()


def test_resampling_keeps_the_pitch():
    resampled = resample(tone(440.0, 44100), 44100)
    assert len(resampled) == SAMPLE_RATE
    loudest = np.abs(np.fft.rfft(resampled)).argmax()  # 1 s of audio: bin = Hz
    assert loudest == 440


def test_wav_round_trip_and_bad_input():
    samples, rate = read_wav(write_wav(tone(880.0, SAMPLE_RATE)))
    assert rate == SAMPLE_RATE
    assert np.allclose(samples, tone(880.0, SAMPLE_RATE), atol=1e-3)
    with pytest.raises(AudioError):
        read_wav(b"this is not audio")


# ---- The detection worker


async def upload(worker, media_dir, name, vehicle="veh-07", seconds=0, key=None):
    """Store a clip as a vehicle would, and ingest its audio_clip event."""
    key = key or f"t-acme/r1/{vehicle}/audio/{name}.wav"
    path = media_dir / f"t-acme/r1/{vehicle}/audio/{name}.wav"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(clip(name))
    message = Envelope(
        msg_id=uuid.uuid4().hex,
        tenant_id="t-acme",
        vehicle_id=vehicle,
        run_id="r1",
        ts=T0 + timedelta(seconds=seconds),
        channel="event",
        data={"type": "audio_clip", "evidence": {"audio": key}},
    ).to_message()
    assert await worker.handle(message) == "event"
    return message["msg_id"]


@pytest.fixture
def detector(worker, tmp_path):
    store = LocalMediaStore(tmp_path, b"test-key")
    return AudioDetector(worker.mongo_db, store, ["t-acme", "t-beta"])


async def open_alerts(worker) -> list[dict]:
    return await TenantDocuments(worker.mongo_db, "t-acme").alerts(active_only=True)


@pytest.mark.anyio
async def test_siren_clip_raises_an_emergency_audio_alert(worker, detector, tmp_path):
    event_id = await upload(worker, tmp_path, "siren-1")
    assert await open_alerts(worker) == []  # the vehicle didn't say what it heard

    assert await detector.poll_once() == 1
    (alert,) = await open_alerts(worker)
    assert alert["alert_id"] == event_id
    assert alert["alert_type"] == "Emergency Audio Detected"
    assert (alert["severity"], alert["source"]) == ("high", "audio-detector")
    assert alert["confidence"] >= 0.8
    assert alert["model_version"] == "audio-hazard 1.0"
    assert alert["evidence"] == {"audio": "t-acme/r1/veh-07/audio/siren-1.wav"}
    assert alert["created_at"] == T0

    # The result stays on the event, and the clip is not analysed again.
    docs = TenantDocuments(worker.mongo_db, "t-acme")
    (event,) = await docs.events(T0, T0 + timedelta(minutes=1))
    assert event["detection"]["label"] == "siren"
    assert event["detection"]["model_version"] == "1.0"
    assert await detector.poll_once() == 0


@pytest.mark.anyio
async def test_each_hazard_sound_raises_its_own_alert_type(worker, detector, tmp_path):
    await upload(worker, tmp_path, "glass_breaking-1", seconds=1)
    await upload(worker, tmp_path, "car_horn-1", seconds=2)
    assert await detector.poll_once() == 2
    alerts = {a["alert_type"]: a["severity"] for a in await open_alerts(worker)}
    assert alerts == {
        "Glass Break-in Detected": "high",
        "Vehicle Alarm Triggered": "medium",
    }


@pytest.mark.anyio
async def test_background_sound_is_recorded_but_raises_no_alert(
    worker, detector, tmp_path
):
    await upload(worker, tmp_path, "background-1")
    assert await detector.poll_once() == 1
    assert await open_alerts(worker) == []
    docs = TenantDocuments(worker.mongo_db, "t-acme")
    (event,) = await docs.events(T0, T0 + timedelta(minutes=1))
    assert event["detection"]["label"] == BACKGROUND
    assert detector.stats == {BACKGROUND: 1}


@pytest.mark.anyio
async def test_a_vehicle_keeps_one_open_alert_per_sound(worker, detector, tmp_path):
    await upload(worker, tmp_path, "siren-1", seconds=1)
    await upload(worker, tmp_path, "siren-2", seconds=2)
    await upload(worker, tmp_path, "siren-1", vehicle="veh-09", seconds=3)
    assert await detector.poll_once() == 3
    alerts = await open_alerts(worker)
    assert sorted(a["vehicle_id"] for a in alerts) == ["veh-07", "veh-09"]

    # Once staff resolve it, the next siren raises a new alert.
    docs = TenantDocuments(worker.mongo_db, "t-acme")
    mine = next(a for a in alerts if a["vehicle_id"] == "veh-07")
    await docs.update_alert_status(mine["alert_id"], "RESOLVED")
    await upload(worker, tmp_path, "siren-2", seconds=4)
    assert await detector.poll_once() == 1
    assert len(await open_alerts(worker)) == 2


@pytest.mark.anyio
async def test_unreadable_or_foreign_clips_are_marked_and_skipped(
    worker, detector, tmp_path
):
    # A clip that was never stored, and a key that points at another vehicle's clip.
    await upload(worker, tmp_path, "siren-1", key="t-acme/r1/veh-07/audio/missing.wav")
    await upload(worker, tmp_path, "siren-1", vehicle="veh-09", seconds=1)
    await upload(
        worker,
        tmp_path,
        "siren-2",
        seconds=2,
        key="t-acme/r1/veh-09/audio/siren-1.wav",
    )
    assert await detector.poll_once() == 3

    alerts = await open_alerts(worker)
    assert [a["vehicle_id"] for a in alerts] == ["veh-09"]
    assert detector.stats == {"siren": 1, "alert": 1, "unreadable": 2}
    assert await detector.poll_once() == 0  # failures are not retried forever


# ---- Deployment: the detector uses the version the registry says is deployed


@pytest.mark.anyio
async def test_publishing_registers_every_version_and_deploys_the_first_once(
    detector,
):
    await detector.publish_models()
    await detector.publish_models()  # as on every restart of the worker
    registry = detector.registry
    versions = await registry.versions(MODEL_NAME)
    assert [v["version"] for v in versions] == ["1.0", "2.0"]
    assert versions[1]["hazards"][-2:] == [
        {
            "sound": "crying_baby",
            "alert_type": "Passenger Sound Detected",
            "severity": "high",
        },
        {"sound": "dog", "alert_type": "Animal Sound Detected", "severity": "medium"},
    ]
    assert versions[1]["metrics"] == load_model("2.0").metrics
    (first,) = await registry.deployments(MODEL_NAME)
    assert (first["version"], first["deployed_by"]) == ("1.0", "system")

    # A restart keeps whatever staff deployed.
    await registry.deploy(MODEL_NAME, "2.0", "ai@example.com")
    await detector.publish_models()
    assert (await registry.deployed(MODEL_NAME))["version"] == "2.0"


@pytest.mark.anyio
async def test_deploying_a_version_changes_what_the_detector_hears_and_back(
    worker, detector, tmp_path
):
    await detector.publish_models()
    registry = detector.registry
    docs = TenantDocuments(worker.mongo_db, "t-acme")

    # 1.0 was never taught a baby crying, so the clip raises nothing.
    await upload(worker, tmp_path, "crying_baby-1")
    assert await detector.poll_once() == 1
    assert await open_alerts(worker) == []

    deployed = await registry.deploy(MODEL_NAME, "2.0", "ai@example.com", " Trial ")
    assert (deployed["previous_version"], deployed["note"]) == ("1.0", "Trial")
    await upload(worker, tmp_path, "crying_baby-1", seconds=1)
    assert await detector.poll_once() == 1
    (alert,) = await open_alerts(worker)
    assert (alert["alert_type"], alert["severity"]) == (
        "Passenger Sound Detected",
        "high",
    )
    assert alert["model_version"] == "audio-hazard 2.0"
    assert "a baby crying" in alert["description"]

    # Rolling back is deploying the earlier version.
    await registry.deploy(MODEL_NAME, "1.0", "ai@example.com", "Rollback")
    await upload(worker, tmp_path, "dog-1", vehicle="veh-09", seconds=2)
    assert await detector.poll_once() == 1
    assert len(await open_alerts(worker)) == 1
    events = await docs.detections("audio_clip", T0)
    assert [e["detection"]["model_version"] for e in events] == ["1.0", "2.0", "1.0"]
    assert [d["version"] for d in await registry.deployments(MODEL_NAME)] == [
        "1.0",
        "2.0",
        "1.0",
    ]


@pytest.mark.anyio
async def test_only_a_registered_version_that_is_not_in_use_can_be_deployed(detector):
    await detector.publish_models()
    registry = detector.registry
    with pytest.raises(UnknownModelVersion):
        await registry.deploy(MODEL_NAME, "3.0", "ai@example.com")
    with pytest.raises(UnknownModelVersion):
        await registry.deploy("no-such-model", "1.0", "ai@example.com")
    with pytest.raises(AlreadyDeployed):
        await registry.deploy(MODEL_NAME, "1.0", "ai@example.com")
    assert len(await registry.deployments(MODEL_NAME)) == 1


@pytest.mark.anyio
async def test_detector_keeps_its_model_when_the_deployed_one_cannot_be_loaded(
    worker, detector, tmp_path
):
    """Another worker may have registered a version this one has no file for."""
    await detector.publish_models()
    registry = detector.registry
    await registry.register(
        MODEL_NAME, "9.9", description="", classes=[], hazards=[], metrics={}
    )
    await registry.deploy(MODEL_NAME, "9.9", "ai@example.com")
    await upload(worker, tmp_path, "siren-1")
    assert await detector.poll_once() == 1
    assert detector.model.version == "1.0"
    (alert,) = await open_alerts(worker)
    assert alert["model_version"] == "audio-hazard 1.0"


# ---- The simulator's clips


@pytest.mark.anyio
async def test_simulated_vehicle_uploads_a_clip_and_reports_it(tmp_path):
    queue = InProcessQueue()
    store = LocalMediaStore(tmp_path, b"test-key")
    simulator = Simulator(queue, run_id="r1", media_store=store)
    vehicle = simulator.vehicles[0]
    await simulator.upload_clip(vehicle)
    await simulator.upload_clip(vehicle)

    first, second = await queue.receive(), await queue.receive()
    assert first["data"]["type"] == "audio_clip"
    key = first["data"]["evidence"]["audio"]
    assert key.startswith("t-acme/r1/veh-07/audio/clip-")
    assert (tmp_path / key).read_bytes() == clip(AUDIO_PLAYLIST[0])
    # The event doesn't say what the clip is, and the next clip is a different one.
    assert set(first["data"]) == {"type", "evidence"}
    assert second["data"]["evidence"]["audio"] != key


def test_simulator_uploads_no_clips_without_a_media_store():
    assert Simulator(InProcessQueue(), run_id="r1").clips == {}

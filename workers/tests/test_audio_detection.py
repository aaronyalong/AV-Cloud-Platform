"""The sound classifier, and the worker that turns uploaded clips into alerts."""

import uuid
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from avdata.media import LocalMediaStore
from avdata.messages import Envelope
from avdata.mongo import TenantDocuments
from workers.audio import (
    BACKGROUND,
    CLASSES,
    CLIPS_DIR,
    SAMPLE_RATE,
    AudioError,
    clip_features,
    load_model,
    read_wav,
    resample,
    write_wav,
)
from workers.detection import AudioDetector
from workers.queue import InProcessQueue
from workers.simulator import AUDIO_PLAYLIST, Simulator

T0 = datetime(2026, 11, 11, 20, 0, 0, tzinfo=UTC)


def clip(name: str) -> bytes:
    return (CLIPS_DIR / f"{name}.wav").read_bytes()


def tone(hz: float, rate: int, seconds: float = 1.0) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    return (0.5 * np.sin(2 * np.pi * hz * t)).astype(np.float32)


# ---- The model


def test_model_recognises_every_demo_clip():
    """The demo clips come from the dataset fold the model was not trained on."""
    model = load_model()
    assert model.classes == CLASSES
    for name in AUDIO_PLAYLIST:
        label, confidence = model.classify(clip(name))
        assert label == name.rsplit("-", 1)[0], name
        assert confidence >= 0.8, name


def test_model_records_how_it_was_measured():
    metrics = load_model().metrics
    assert metrics["dataset"] == "ESC-50"
    assert metrics["test_accuracy"] >= 0.9
    assert metrics["cross_validation_accuracy"] >= 0.85
    assert set(metrics["recall"]) == set(CLASSES)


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

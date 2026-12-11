"""Sound classification for hazard alerts: audio features and a small trained model.

A clip becomes 120 numbers: for each of 40 mel bands, its average level, how
much that level varies, and how quickly it changes. A logistic-regression
model, trained on the ESC-50 dataset by scripts/train_audio_model.py, turns
those numbers into a probability for each class.

Each trained version is one file in audio_models/. Which one the detector
uses is a deployment decision, recorded in the model registry.
"""

import io
import json
import wave
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16000
FRAME = 512  # 32 ms
HOP = 256
MEL_BANDS = 40
# A frame this far below the clip's loudest frame counts as silence.
SILENCE_DB = 60.0

BACKGROUND = "background"

MODEL_NAME = "audio-hazard"
MODELS_DIR = Path(__file__).parent / "audio_models"
# The version a fresh installation deploys first.
DEFAULT_VERSION = "1.0"
CLIPS_DIR = Path(__file__).parent / "audio_clips"


class AudioError(ValueError):
    """The bytes are not a WAV file this module can read."""


def read_wav(data: bytes) -> tuple[np.ndarray, int]:
    """Decode 16-bit PCM WAV bytes to mono samples in [-1, 1] and their rate."""
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            if wav.getsampwidth() != 2:
                raise AudioError("only 16-bit PCM audio is supported")
            rate, channels = wav.getframerate(), wav.getnchannels()
            frames = wav.readframes(wav.getnframes())
    except (wave.Error, EOFError) as error:
        raise AudioError(f"not a readable WAV file: {error}") from error
    samples = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    return samples, rate


def write_wav(samples: np.ndarray, rate: int = SAMPLE_RATE) -> bytes:
    """Encode mono samples in [-1, 1] as 16-bit PCM WAV bytes."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())
    return buffer.getvalue()


def resample(samples: np.ndarray, rate: int, target: int = SAMPLE_RATE) -> np.ndarray:
    """Change the sample rate by trimming or padding the clip's spectrum."""
    if rate == target or len(samples) == 0:
        return samples
    length = round(len(samples) * target / rate)
    spectrum = np.fft.rfft(samples)
    resized = np.zeros(length // 2 + 1, dtype=spectrum.dtype)
    keep = min(len(spectrum), len(resized))
    resized[:keep] = spectrum[:keep]
    return (np.fft.irfft(resized, length) * (length / len(samples))).astype(np.float32)


@cache
def _mel_filters() -> np.ndarray:
    """Triangular filters that group FFT bins into mel bands (bands x bins)."""

    def to_mel(hz: np.ndarray | float) -> np.ndarray:
        return 2595.0 * np.log10(1.0 + np.asarray(hz) / 700.0)

    edges_mel = np.linspace(to_mel(50.0), to_mel(SAMPLE_RATE / 2), MEL_BANDS + 2)
    edges_hz = 700.0 * (10.0 ** (edges_mel / 2595.0) - 1.0)
    bins = np.fft.rfftfreq(FRAME, 1.0 / SAMPLE_RATE)
    filters = np.zeros((MEL_BANDS, len(bins)), dtype=np.float32)
    for band in range(MEL_BANDS):
        low, centre, high = edges_hz[band : band + 3]
        rising = (bins - low) / (centre - low)
        falling = (high - bins) / (high - centre)
        filters[band] = np.clip(np.minimum(rising, falling), 0.0, None)
    return filters


def clip_features(samples: np.ndarray, rate: int) -> np.ndarray:
    """The 120 numbers that describe a clip. All zeros for a silent clip."""
    samples = resample(samples, rate)
    if len(samples) < FRAME:
        samples = np.pad(samples, (0, FRAME - len(samples)))
    count = 1 + (len(samples) - FRAME) // HOP
    index = np.arange(FRAME)[None, :] + HOP * np.arange(count)[:, None]
    power = np.abs(np.fft.rfft(samples[index] * np.hanning(FRAME), axis=1)) ** 2
    level = 10.0 * np.log10(power @ _mel_filters().T + 1e-10)  # frames x bands

    loudness = level.max(axis=1)
    heard = level[loudness > max(loudness.max() - SILENCE_DB, -80.0)]
    if len(heard) < 2:
        return np.zeros(3 * MEL_BANDS, dtype=np.float32)
    change = np.abs(np.diff(heard, axis=0)).mean(axis=0)
    return np.concatenate([heard.mean(axis=0), heard.std(axis=0), change]).astype(
        np.float32
    )


@dataclass(frozen=True)
class AudioModel:
    version: str
    classes: tuple[str, ...]
    mean: np.ndarray
    scale: np.ndarray
    weights: np.ndarray  # classes x features
    bias: np.ndarray
    metrics: dict
    description: str = ""

    def probabilities(self, features: np.ndarray) -> np.ndarray:
        scores = self.weights @ ((features - self.mean) / self.scale) + self.bias
        scores = np.exp(scores - scores.max())
        return scores / scores.sum()

    def classify(self, wav_bytes: bytes) -> tuple[str, float]:
        """The most likely class for a WAV clip, and the model's confidence in it."""
        samples, rate = read_wav(wav_bytes)
        probabilities = self.probabilities(clip_features(samples, rate))
        best = int(probabilities.argmax())
        return self.classes[best], float(probabilities[best])

    def to_json(self) -> str:
        return json.dumps(
            {
                "version": self.version,
                "description": self.description,
                "classes": list(self.classes),
                "metrics": self.metrics,
                "mean": np.round(self.mean, 5).tolist(),
                "scale": np.round(self.scale, 5).tolist(),
                "weights": np.round(self.weights, 5).tolist(),
                "bias": np.round(self.bias, 5).tolist(),
            },
            indent=1,
        )


def model_path(version: str) -> Path:
    return MODELS_DIR / f"{MODEL_NAME}-{version}.json"


def available_versions() -> list[str]:
    """The versions this installation has a model file for, oldest first."""
    prefix = f"{MODEL_NAME}-"
    versions = [path.stem.removeprefix(prefix) for path in MODELS_DIR.glob("*.json")]
    return sorted(versions, key=lambda v: [int(part) for part in v.split(".")])


@cache
def load_model(version: str = DEFAULT_VERSION) -> AudioModel:
    stored = json.loads(model_path(version).read_text())
    return AudioModel(
        version=stored["version"],
        classes=tuple(stored["classes"]),
        mean=np.array(stored["mean"], dtype=np.float32),
        scale=np.array(stored["scale"], dtype=np.float32),
        weights=np.array(stored["weights"], dtype=np.float32),
        bias=np.array(stored["bias"], dtype=np.float32),
        metrics=stored["metrics"],
        description=stored.get("description", ""),
    )

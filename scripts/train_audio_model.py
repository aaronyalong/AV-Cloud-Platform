"""Train the sound classifier on ESC-50 and save it with a few demo clips.

    uv run python scripts/train_audio_model.py

Downloads the needed ESC-50 clips once into data/esc50/ (about 190 MB, not
committed). ESC-50 ships in five folds: folds 1-4 train the model and fold 5,
which the model never sees, measures it and supplies the demo clips.

ESC-50: K. J. Piczak, "ESC: Dataset for Environmental Sound Classification",
ACM Multimedia 2015. https://github.com/karolpiczak/ESC-50 (CC BY-NC).
"""

import csv
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from workers.audio import (
    BACKGROUND,
    CLASSES,
    CLIPS_DIR,
    MODEL_PATH,
    AudioModel,
    clip_features,
    read_wav,
    resample,
    write_wav,
)

SOURCE = "https://raw.githubusercontent.com/karolpiczak/ESC-50/master"
DATA_DIR = Path("data/esc50")
MODEL_VERSION = "1.0"
HELD_OUT_FOLD = 5

# ESC-50 category -> our class. Everything a vehicle hears that isn't a hazard.
HAZARDS = {"siren": "siren", "car_horn": "car_horn", "glass_breaking": "glass_breaking"}
BACKGROUND_CATEGORIES = (
    "engine",
    "rain",
    "wind",
    "train",
    "airplane",
    "helicopter",
    "thunderstorm",
    "footsteps",
)
# Demo clips per class, taken from the held-out fold.
DEMO_CLIPS = {"siren": 2, "car_horn": 2, "glass_breaking": 2, BACKGROUND: 3}


def download() -> list[dict]:
    """Fetch the metadata and the clips we use. Returns one row per clip."""
    (DATA_DIR / "audio").mkdir(parents=True, exist_ok=True)
    meta = DATA_DIR / "esc50.csv"
    if not meta.exists():
        urllib.request.urlretrieve(f"{SOURCE}/meta/esc50.csv", meta)
    with meta.open() as file:
        rows = [
            {**row, "label": HAZARDS.get(row["category"], BACKGROUND)}
            for row in csv.DictReader(file)
            if row["category"] in HAZARDS or row["category"] in BACKGROUND_CATEGORIES
        ]

    def fetch(row: dict) -> None:
        path = DATA_DIR / "audio" / row["filename"]
        if not path.exists():
            partial = path.with_suffix(".part")
            urllib.request.urlretrieve(f"{SOURCE}/audio/{row['filename']}", partial)
            partial.rename(path)

    missing = sum(not (DATA_DIR / "audio" / r["filename"]).exists() for r in rows)
    print(f"{len(rows)} clips needed, {missing} to download")
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(fetch, rows))
    return rows


def train(features: np.ndarray, labels: np.ndarray) -> tuple[np.ndarray, ...]:
    """Fit logistic regression by gradient descent. Returns mean, scale, weights, bias.

    Each class counts equally, however many clips it has, because background
    clips outnumber each hazard eight to one.
    """
    mean, scale = features.mean(axis=0), features.std(axis=0) + 1e-6
    x = (features - mean) / scale
    onehot = np.eye(len(CLASSES), dtype=np.float32)[labels]
    weight = (len(labels) / (len(CLASSES) * onehot.sum(axis=0)))[labels][:, None]
    weights = np.zeros((len(CLASSES), x.shape[1]), dtype=np.float32)
    bias = np.zeros(len(CLASSES), dtype=np.float32)
    for _ in range(3000):
        scores = x @ weights.T + bias
        scores -= scores.max(axis=1, keepdims=True)
        probabilities = np.exp(scores)
        probabilities /= probabilities.sum(axis=1, keepdims=True)
        error = (probabilities - onehot) * weight / len(labels)
        weights -= 0.3 * (error.T @ x + 0.01 * weights)
        bias -= 0.3 * error.sum(axis=0)
    return mean, scale, weights, bias


def predict(model: tuple[np.ndarray, ...], features: np.ndarray) -> np.ndarray:
    mean, scale, weights, bias = model
    return (((features - mean) / scale) @ weights.T + bias).argmax(axis=1)


def main() -> None:
    rows = download()
    print("Extracting features")
    features, labels, folds = [], [], []
    for row in rows:
        samples, rate = read_wav((DATA_DIR / "audio" / row["filename"]).read_bytes())
        features.append(clip_features(samples, rate))
        labels.append(CLASSES.index(row["label"]))
        folds.append(int(row["fold"]))
    features, labels, folds = np.array(features), np.array(labels), np.array(folds)

    # How well the approach works overall: train on four folds, test on the fifth.
    fold_accuracy = []
    for fold in range(1, 6):
        model = train(features[folds != fold], labels[folds != fold])
        hits = predict(model, features[folds == fold]) == labels[folds == fold]
        fold_accuracy.append(float(hits.mean()))
    print("Accuracy by fold:", [round(a, 3) for a in fold_accuracy])

    held_out = folds == HELD_OUT_FOLD
    model = train(features[~held_out], labels[~held_out])
    predicted, actual = predict(model, features[held_out]), labels[held_out]
    recall = {
        name: round(float((predicted[actual == i] == i).mean()), 3)
        for i, name in enumerate(CLASSES)
    }
    precision = {
        name: round(float((actual[predicted == i] == i).mean()), 3)
        for i, name in enumerate(CLASSES)
    }
    metrics = {
        "dataset": "ESC-50",
        "training_clips": int((~held_out).sum()),
        "test_clips": int(held_out.sum()),
        "test_accuracy": round(float((predicted == actual).mean()), 3),
        "cross_validation_accuracy": round(float(np.mean(fold_accuracy)), 3),
        "recall": recall,
        "precision": precision,
    }
    for key, value in metrics.items():
        print(f"{key}: {value}")

    mean, scale, weights, bias = model
    saved = AudioModel(MODEL_VERSION, CLASSES, mean, scale, weights, bias, metrics)
    MODEL_PATH.write_text(saved.to_json() + "\n")
    print(f"Saved {MODEL_PATH}")

    # Demo clips: held-out clips the saved model gets right, at 16 kHz to stay small.
    CLIPS_DIR.mkdir(exist_ok=True)
    for old in CLIPS_DIR.glob("*.wav"):
        old.unlink()
    wanted = dict(DEMO_CLIPS)
    for row, is_held_out in zip(rows, held_out, strict=True):
        if not is_held_out or not wanted.get(row["label"]):
            continue
        samples, rate = read_wav((DATA_DIR / "audio" / row["filename"]).read_bytes())
        clip = write_wav(resample(samples, rate))
        label, confidence = saved.classify(clip)
        if label != row["label"] or confidence < 0.8:
            continue
        number = DEMO_CLIPS[label] - wanted[label] + 1
        name = f"{label}-{number}.wav"
        (CLIPS_DIR / name).write_bytes(clip)
        wanted[label] -= 1
        print(f"{name}: {row['category']} ({row['filename']}), {confidence:.2f}")
    if any(wanted.values()):
        raise SystemExit(f"Not enough confident demo clips: {wanted}")


if __name__ == "__main__":
    main()

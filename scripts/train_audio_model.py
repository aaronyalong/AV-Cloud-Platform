"""Train one version of the sound classifier on ESC-50 and save it.

    uv run python scripts/train_audio_model.py --version 2.0

Downloads the needed ESC-50 clips once into data/esc50/ (about 220 MB, not
committed). ESC-50 ships in five folds: folds 1-4 train the model and fold 5,
which the model never sees, measures it and supplies the demo clips.

The script saves the model file. Putting a version into use is a separate
step, taken on the Model Deployment page.

ESC-50: K. J. Piczak, "ESC: Dataset for Environmental Sound Classification",
ACM Multimedia 2015. https://github.com/karolpiczak/ESC-50 (CC BY-NC).
"""

import argparse
import csv
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from workers.audio import (
    BACKGROUND,
    CLIPS_DIR,
    AudioModel,
    available_versions,
    clip_features,
    load_model,
    model_path,
    read_wav,
    resample,
    write_wav,
)
from workers.detection import MIN_CONFIDENCE

SOURCE = "https://raw.githubusercontent.com/karolpiczak/ESC-50/master"
DATA_DIR = Path("data/esc50")
HELD_OUT_FOLD = 5

# Each version: what it is, and the ESC-50 categories it learns as hazards.
# A class has the name of its ESC-50 category.
VERSIONS: dict[str, dict] = {
    "1.0": {
        "description": "Hears sirens, car horns, and breaking glass.",
        "hazards": ("siren", "car_horn", "glass_breaking"),
    },
    "2.0": {
        "description": "Also hears a baby crying and a dog barking, for a "
        "child or a pet left in a vehicle.",
        "hazards": ("siren", "car_horn", "glass_breaking", "crying_baby", "dog"),
    },
}
# Everything else a vehicle hears. Every version learns these as background.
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
DEMO_CLIPS = {BACKGROUND: 3}
DEMO_CLIPS_PER_HAZARD = 2


def download(hazards: tuple[str, ...]) -> list[dict]:
    """Fetch the metadata and the clips we use. Returns one row per clip."""
    (DATA_DIR / "audio").mkdir(parents=True, exist_ok=True)
    meta = DATA_DIR / "esc50.csv"
    if not meta.exists():
        urllib.request.urlretrieve(f"{SOURCE}/meta/esc50.csv", meta)
    with meta.open() as file:
        rows = [
            {
                **row,
                "label": row["category"] if row["category"] in hazards else BACKGROUND,
            }
            for row in csv.DictReader(file)
            if row["category"] in hazards or row["category"] in BACKGROUND_CATEGORIES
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


def train(
    features: np.ndarray, labels: np.ndarray, class_count: int
) -> tuple[np.ndarray, ...]:
    """Fit logistic regression by gradient descent. Returns mean, scale, weights, bias.

    Each class counts equally, however many clips it has, because background
    clips outnumber each hazard eight to one.
    """
    mean, scale = features.mean(axis=0), features.std(axis=0) + 1e-6
    x = (features - mean) / scale
    onehot = np.eye(class_count, dtype=np.float32)[labels]
    weight = (len(labels) / (class_count * onehot.sum(axis=0)))[labels][:, None]
    weights = np.zeros((class_count, x.shape[1]), dtype=np.float32)
    bias = np.zeros(class_count, dtype=np.float32)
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


def raises_no_alert(model: AudioModel, clip: bytes) -> bool:
    label, confidence = model.classify(clip)
    return label == BACKGROUND or confidence < MIN_CONFIDENCE


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--version", required=True, choices=sorted(VERSIONS))
    version = parser.parse_args().version
    hazards = VERSIONS[version]["hazards"]
    classes = (BACKGROUND, *hazards)

    rows = download(hazards)
    print("Extracting features")
    features, labels, folds = [], [], []
    for row in rows:
        samples, rate = read_wav((DATA_DIR / "audio" / row["filename"]).read_bytes())
        features.append(clip_features(samples, rate))
        labels.append(classes.index(row["label"]))
        folds.append(int(row["fold"]))
    features, labels, folds = np.array(features), np.array(labels), np.array(folds)

    # How well the approach works overall: train on four folds, test on the fifth.
    fold_accuracy = []
    for fold in range(1, 6):
        model = train(features[folds != fold], labels[folds != fold], len(classes))
        hits = predict(model, features[folds == fold]) == labels[folds == fold]
        fold_accuracy.append(float(hits.mean()))
    print("Accuracy by fold:", [round(a, 3) for a in fold_accuracy])

    held_out = folds == HELD_OUT_FOLD
    model = train(features[~held_out], labels[~held_out], len(classes))
    predicted, actual = predict(model, features[held_out]), labels[held_out]
    recall = {
        name: round(float((predicted[actual == i] == i).mean()), 3)
        for i, name in enumerate(classes)
    }
    precision = {
        name: round(float((actual[predicted == i] == i).mean()), 3)
        for i, name in enumerate(classes)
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
    saved = AudioModel(
        version,
        classes,
        mean,
        scale,
        weights,
        bias,
        metrics,
        VERSIONS[version]["description"],
    )
    path = model_path(version)
    path.parent.mkdir(exist_ok=True)
    path.write_text(saved.to_json() + "\n")
    load_model.cache_clear()
    print(f"Saved {path}")

    # Demo clips: held-out clips the saved model gets right, at 16 kHz to stay
    # small. A class that already has clips keeps them, so every version is
    # tried on the same recordings. A clip for a sound that an earlier version
    # was never taught must also be one that version raises no alert for, so
    # the clip shows what deploying the newer version changes.
    untaught = [
        (other, load_model(other)) for other in available_versions() if other != version
    ]
    CLIPS_DIR.mkdir(exist_ok=True)
    wanted = {
        label: DEMO_CLIPS.get(label, DEMO_CLIPS_PER_HAZARD)
        for label in classes
        if not any(CLIPS_DIR.glob(f"{label}-*.wav"))
    }
    total = dict(wanted)
    for row, is_held_out in zip(rows, held_out, strict=True):
        if not is_held_out or not wanted.get(row["label"]):
            continue
        samples, rate = read_wav((DATA_DIR / "audio" / row["filename"]).read_bytes())
        clip = write_wav(resample(samples, rate))
        label, confidence = saved.classify(clip)
        if label != row["label"] or confidence < 0.8:
            continue
        if not all(
            raises_no_alert(other_model, clip)
            for _, other_model in untaught
            if label not in other_model.classes
        ):
            continue
        number = total[label] - wanted[label] + 1
        name = f"{label}-{number}.wav"
        (CLIPS_DIR / name).write_bytes(clip)
        wanted[label] -= 1
        print(f"{name}: {row['category']} ({row['filename']}), {confidence:.2f}")
    if any(wanted.values()):
        raise SystemExit(f"Not enough confident demo clips: {wanted}")

    # How earlier versions treat the sounds only this version was taught.
    for other, other_model in untaught:
        new_sounds = [label for label in hazards if label not in other_model.classes]
        if not new_sounds:
            continue
        clips = [
            write_wav(
                resample(*read_wav((DATA_DIR / "audio" / r["filename"]).read_bytes()))
            )
            for r, is_held_out in zip(rows, held_out, strict=True)
            if is_held_out and r["label"] in new_sounds
        ]
        false_alerts = sum(not raises_no_alert(other_model, clip) for clip in clips)
        print(
            f"Version {other} was not taught {', '.join(new_sounds)}: it would raise"
            f" an alert for {false_alerts} of the {len(clips)} held-out clips"
        )


if __name__ == "__main__":
    main()

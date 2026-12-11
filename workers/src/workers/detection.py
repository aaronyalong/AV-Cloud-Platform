"""Audio detection worker: classifies the clips vehicles upload and raises alerts.

It polls for stored audio_clip events that have no detection yet, so it works
the same whether an event arrived through the queue or the HTTP ingest route.
Each event is analysed once; the result is kept on the event.
"""

import asyncio
import logging
from collections import Counter
from datetime import UTC, datetime

from pymongo.asynchronous.database import AsyncDatabase

from avdata.media import MediaKey, MediaKeyError, MediaStore
from avdata.messages import scenario_name
from avdata.mongo import TenantDocuments
from workers.audio import AudioError, AudioModel, load_model

logger = logging.getLogger(__name__)

AUDIO_EVENT = "audio_clip"
MODEL_NAME = "audio-hazard"
POLL_INTERVAL_S = 1.0
# Below this confidence a hazard sound is recorded on the event but raises no alert.
MIN_CONFIDENCE = 0.6
# Sound class -> (alert type, severity, how the alert describes the sound).
ALERT_FOR_SOUND = {
    "siren": ("Emergency Audio Detected", "high", "a siren"),
    "glass_breaking": ("Glass Break-in Detected", "high", "breaking glass"),
    "car_horn": ("Vehicle Alarm Triggered", "medium", "a car horn"),
}


class AudioDetector:
    def __init__(
        self,
        mongo_db: AsyncDatabase,
        media_store: MediaStore,
        tenant_ids: list[str],
        model: AudioModel | None = None,
    ) -> None:
        self.mongo_db = mongo_db
        self.media_store = media_store
        self.tenant_ids = tenant_ids
        self.model = model or load_model()
        self.stats: Counter[str] = Counter()

    async def poll_once(self) -> int:
        """Analyse every waiting clip. Returns how many were analysed."""
        analysed = 0
        for tenant_id in self.tenant_ids:
            docs = TenantDocuments(self.mongo_db, tenant_id)
            for event in await docs.events_awaiting_detection(AUDIO_EVENT):
                detection = await self._classify(tenant_id, event)
                # Recording first means a clip can't raise an alert twice.
                if not await docs.record_detection(event["event_id"], detection):
                    continue
                analysed += 1
                self.stats[detection.get("label", "unreadable")] += 1
                await self._raise_alert(docs, event, detection)
        return analysed

    async def _classify(self, tenant_id: str, event: dict) -> dict:
        detection: dict = {
            "model": MODEL_NAME,
            "model_version": self.model.version,
            "analysed_at": datetime.now(UTC),
        }
        try:
            clip = await asyncio.to_thread(self._read_clip, tenant_id, event)
            label, confidence = self.model.classify(clip)
        except (MediaKeyError, AudioError, OSError) as error:
            logger.warning(
                "Could not analyse clip for %s: %s", event["event_id"], error
            )
            return {**detection, "error": str(error)}
        return {**detection, "label": label, "confidence": round(confidence, 3)}

    def _read_clip(self, tenant_id: str, event: dict) -> bytes:
        """The event's audio clip. Its key must belong to this tenant and vehicle."""
        evidence = event["data"].get("evidence")
        key = evidence.get("audio") if isinstance(evidence, dict) else None
        if not isinstance(key, str):
            raise MediaKeyError("the event names no audio clip")
        parsed = MediaKey.parse(key)
        if (parsed.tenant_id, parsed.vehicle_id) != (tenant_id, event["vehicle_id"]):
            raise MediaKeyError("the clip belongs to another tenant or vehicle")
        return self.media_store.read_bytes(str(parsed))

    async def _raise_alert(
        self, docs: TenantDocuments, event: dict, detection: dict
    ) -> None:
        """Raise an alert for a confidently detected hazard sound.

        As with collisions, a vehicle keeps one open alert per type.
        """
        sound = ALERT_FOR_SOUND.get(detection.get("label"))
        if sound is None or detection["confidence"] < MIN_CONFIDENCE:
            return
        alert_type, severity, heard = sound
        if not await docs.is_alert_enabled(alert_type, detection["confidence"]):
            return
        open_alerts = await docs.alerts(
            vehicle_id=event["vehicle_id"], active_only=True
        )
        if any(alert["alert_type"] == alert_type for alert in open_alerts):
            return
        await docs.create_alert(
            alert_id=event["event_id"],
            vehicle_id=event["vehicle_id"],
            alert_type=alert_type,
            severity=severity,
            description=(
                f"The audio model heard {heard} in a clip from the vehicle's"
                f" microphone ({detection['confidence']:.0%} confidence)."
            ),
            source="audio-detector",
            created_at=event["ts"],
            evidence={"audio": event["data"]["evidence"]["audio"]},
            confidence=detection["confidence"],
            model_version=f"{MODEL_NAME} {self.model.version}",
            run_id=event["run_id"],
            scenario=scenario_name(event["data"]),
        )
        self.stats["alert"] += 1

    async def run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:
                logger.exception("Audio detection failed")
            await asyncio.sleep(POLL_INTERVAL_S)

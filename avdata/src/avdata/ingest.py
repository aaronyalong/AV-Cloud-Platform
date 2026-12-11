"""Shared message ingestor: validates vehicle envelopes and stores each once.

All Postgres writes go through tenant_transaction and all Mongo writes
through TenantDocuments, so a message can only touch its own tenant's data.
Both the background queue worker and the HTTP ingest route share this class.
"""

import logging
from collections import Counter

from pydantic import ValidationError
from pymongo.asynchronous.database import AsyncDatabase
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from avdata.connectivity import OFFLINE, ONLINE, connectivity_status
from avdata.media import MediaKey, MediaKeyError
from avdata.messages import (
    CommandAck,
    Envelope,
    EventData,
    TelemetryData,
    scenario_name,
)
from avdata.mongo import TenantDocuments
from avdata.postgres import tenant_transaction

logger = logging.getLogger(__name__)

# Event types that need staff attention, and the alert type each one raises.
ALERT_FOR_EVENT = {
    "collision": "Collision Detected",
    "harsh_braking": "Harsh Braking",
    "glass_break": "Glass Break-in Detected",
    "vehicle_alarm": "Vehicle Alarm Triggered",
    "emergency_audio": "Emergency Audio Detected",
    "passenger_sound": "Passenger Sound Detected",
    "animal_sound": "Animal Sound Detected",
}


class MessageIngestor:
    def __init__(self, engine: AsyncEngine, mongo_db: AsyncDatabase) -> None:
        self.engine = engine
        self.mongo_db = mongo_db
        self.stats: Counter[str] = Counter()
        self._known_vehicles: set[tuple[str, str]] = set()

    async def handle(self, message: dict) -> str:
        """Process one message and return what happened to it."""
        outcome = await self._handle(message)
        self.stats[outcome] += 1
        return outcome

    async def _handle(self, message: dict) -> str:
        try:
            envelope = Envelope.model_validate(message)
        except ValidationError as error:
            logger.warning("Rejected invalid message: %s", error.errors()[0]["msg"])
            return "rejected"
        if not await self._has_device(envelope):
            logger.warning(
                "Rejected message for unknown vehicle %s/%s",
                envelope.tenant_id,
                envelope.vehicle_id,
            )
            return "rejected"

        match envelope.channel:
            case "telemetry":
                try:
                    TelemetryData.model_validate(envelope.data)
                except ValidationError:
                    return "rejected"
                docs = TenantDocuments(self.mongo_db, envelope.tenant_id)
                stored = await docs.add_telemetry_sample(envelope)
                return "telemetry" if stored else "duplicate"
            case "heartbeat":
                await self._record_heartbeat(envelope)
                return "heartbeat"
            case "disconnect":
                await self._record_disconnect(envelope)
                return "disconnect"
            case "event":
                try:
                    event = EventData.model_validate(envelope.data)
                except ValidationError:
                    return "rejected"
                docs = TenantDocuments(self.mongo_db, envelope.tenant_id)
                if not await docs.add_event(envelope):
                    return "duplicate"
                await self._raise_alert(docs, envelope, event)
                return "event"
            case "cmd-ack":
                try:
                    ack = CommandAck.model_validate(envelope.data)
                except ValidationError:
                    return "rejected"
                return await self._record_ack(envelope, ack)
            case _:
                return "ignored"

    async def _has_device(self, envelope: Envelope) -> bool:
        """Only registered vehicles with a device may send data. Cached once seen."""
        key = (envelope.tenant_id, envelope.vehicle_id)
        if key in self._known_vehicles:
            return True
        async with tenant_transaction(self.engine, envelope.tenant_id) as conn:
            found = await conn.scalar(
                text("SELECT 1 FROM iot_device WHERE vehicle_id = :v"),
                {"v": envelope.vehicle_id},
            )
        if found:
            self._known_vehicles.add(key)
        return bool(found)

    async def _raise_alert(
        self, docs: TenantDocuments, envelope: Envelope, event: EventData
    ) -> None:
        """Raise an alert for a newly stored event that needs staff attention.

        A vehicle keeps one open alert per type: until it is resolved, further
        events of that type are stored without raising another alert. The
        alert's id is the event's msg_id, which links the two.
        """
        alert_type = ALERT_FOR_EVENT.get(event.type)
        if alert_type is None:
            return

        confidence = _parse_confidence(envelope.data.get("confidence"))
        if not await docs.is_alert_enabled(alert_type, confidence):
            return

        open_alerts = await docs.alerts(
            vehicle_id=envelope.vehicle_id, active_only=True
        )
        if any(alert["alert_type"] == alert_type for alert in open_alerts):
            return

        evidence = _extract_evidence(
            envelope.tenant_id, envelope.vehicle_id, envelope.data.get("evidence")
        )
        model_version = envelope.data.get("model_version")
        speed = envelope.data.get("speed_kmh")
        custom_description = envelope.data.get("description")
        if isinstance(custom_description, str) and custom_description.strip():
            description = custom_description.strip()
        else:
            description = "Reported by the vehicle" + (
                f" at {speed} km/h." if speed is not None else "."
            )
        await docs.create_alert(
            alert_id=envelope.msg_id,
            vehicle_id=envelope.vehicle_id,
            alert_type=alert_type,
            severity=event.severity,
            description=description,
            source="vehicle-event",
            created_at=envelope.ts,
            evidence=evidence,
            confidence=confidence,
            model_version=str(model_version) if model_version is not None else None,
            run_id=envelope.run_id,
            scenario=scenario_name(envelope.data),
        )
        self.stats["alert"] += 1

    async def check_connectivity_alerts(self, tenant_ids: list[str]) -> int:
        """Raise a disconnect alert when a vehicle goes OFFLINE, and resolve on recovery."""
        raised = 0
        for tenant_id in tenant_ids:
            async with tenant_transaction(self.engine, tenant_id) as conn:
                now = await conn.scalar(text("SELECT now()"))
                rows = (
                    await conn.execute(
                        text("""
                            SELECT v.vehicle_id, t.status AS tenant_status,
                                   d.last_heartbeat_at, d.last_disconnect_at
                            FROM vehicle v
                            JOIN tenant t USING (tenant_id)
                            LEFT JOIN iot_device d USING (tenant_id, vehicle_id)
                        """)
                    )
                ).mappings()
                statuses = [
                    (
                        row["vehicle_id"],
                        connectivity_status(
                            now,
                            row["last_heartbeat_at"],
                            row["last_disconnect_at"],
                            row["tenant_status"],
                        ),
                    )
                    for row in rows
                ]

            docs = TenantDocuments(self.mongo_db, tenant_id)
            enabled = await docs.is_alert_enabled("Vehicle Disconnected")
            for vehicle_id, status in statuses:
                open_disconnects = [
                    alert
                    for alert in await docs.alerts(
                        vehicle_id=vehicle_id, active_only=True
                    )
                    if alert["alert_type"] == "Vehicle Disconnected"
                ]
                if status == OFFLINE and enabled and not open_disconnects:
                    await docs.create_alert(
                        vehicle_id=vehicle_id,
                        alert_type="Vehicle Disconnected",
                        severity="high",
                        description="No heartbeat received within the 90-second window.",
                        source="connectivity-monitor",
                        created_at=now,
                    )
                    self.stats["alert"] += 1
                    raised += 1
                elif status == ONLINE and open_disconnects:
                    for alert in open_disconnects:
                        await docs.update_alert_status(
                            alert["alert_id"],
                            "RESOLVED",
                            note="Vehicle heartbeat resumed.",
                            source="connectivity-monitor",
                        )
        return raised

    async def _record_heartbeat(self, envelope: Envelope) -> None:
        # GREATEST ignores NULLs and stops a replayed old heartbeat moving time back.
        params = {"v": envelope.vehicle_id, "ts": envelope.ts}
        async with tenant_transaction(self.engine, envelope.tenant_id) as conn:
            await conn.execute(
                text(
                    "UPDATE iot_device SET last_heartbeat_at = GREATEST(last_heartbeat_at, :ts)"
                    " WHERE vehicle_id = :v"
                ),
                params,
            )
            await conn.execute(
                text(
                    "UPDATE vehicle SET last_seen_at = GREATEST(last_seen_at, :ts)"
                    " WHERE vehicle_id = :v"
                ),
                params,
            )

    async def _record_disconnect(self, envelope: Envelope) -> None:
        async with tenant_transaction(self.engine, envelope.tenant_id) as conn:
            await conn.execute(
                text(
                    "UPDATE iot_device SET last_disconnect_at = GREATEST(last_disconnect_at, :ts)"
                    " WHERE vehicle_id = :v"
                ),
                {"v": envelope.vehicle_id, "ts": envelope.ts},
            )

    async def _record_ack(self, envelope: Envelope, ack: CommandAck) -> str:
        """SENT -> ACKED/REJECTED, once. A repeated ack changes nothing."""
        params = {
            "id": ack.command_id,
            "v": envelope.vehicle_id,
            "status": ack.status,
            "ts": envelope.ts,
        }
        async with tenant_transaction(self.engine, envelope.tenant_id) as conn:
            updated = await conn.execute(
                text(
                    "UPDATE vehicle_command SET status = :status, acked_at = :ts"
                    " WHERE command_id = :id AND vehicle_id = :v AND status = 'SENT'"
                ),
                params,
            )
            if updated.rowcount:
                return "cmd-ack"
            known = await conn.scalar(
                text(
                    "SELECT 1 FROM vehicle_command WHERE command_id = :id AND vehicle_id = :v"
                ),
                params,
            )
        return "duplicate" if known else "rejected"


def _parse_confidence(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    return value if 0.0 <= value <= 1.0 else None


def _extract_evidence(
    tenant_id: str, vehicle_id: str, raw: object
) -> dict[str, str] | None:
    """Keep only well-formed media keys scoped to this tenant and vehicle."""
    if not isinstance(raw, dict):
        return None
    cleaned: dict[str, str] = {}
    for slot in ("audio", "frame", "clip"):
        key = raw.get(slot)
        if not isinstance(key, str):
            continue
        try:
            parsed = MediaKey.parse(key)
        except MediaKeyError:
            continue
        if parsed.tenant_id == tenant_id and parsed.vehicle_id == vehicle_id:
            cleaned[slot] = str(parsed)
    return cleaned or None

"""MongoDB collections and indexes, limited to features DocumentDB supports.

Create the indexes once per environment (safe to repeat):
    uv run --env-file .env python -m avdata.mongo
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, IndexModel, ReturnDocument
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.errors import DuplicateKeyError

from avdata.alerts import (
    ACTIVE_ALERT_STATUSES,
    ALERT_CATALOG,
    ALERT_SEVERITIES,
    ALERT_STATUS_ACTIVE,
    ALERT_STATUSES,
    RESOLVED_ALERT_STATUSES,
    AlertConflict,
    normalize_alert_status,
    resolve_alert_type,
    validate_status_transition,
)
from avdata.messages import Envelope
from avdata.scope import vehicle_scope

TELEMETRY = "telemetry"
EVENTS = "events"
ALERTS = "alerts"
ALERT_RULES = "alert_rules"

TELEMETRY_RETENTION = timedelta(days=90)
EVENT_RETENTION = timedelta(days=365)

# Mongo has no row-level security, so every query index starts with tenant_id
# and every avdata query filters on it.
INDEXES: dict[str, list[IndexModel]] = {
    TELEMETRY: [
        # One bucket per tenant, run, vehicle, and minute. Also serves run queries.
        IndexModel(
            [
                ("tenant_id", ASCENDING),
                ("run_id", ASCENDING),
                ("vehicle_id", ASCENDING),
                ("bucket_start", ASCENDING),
            ],
            name="bucket_key",
            unique=True,
        ),
        IndexModel(
            [
                ("tenant_id", ASCENDING),
                ("vehicle_id", ASCENDING),
                ("bucket_start", ASCENDING),
            ],
            name="tenant_vehicle_time",
        ),
        # Each document expires at its own expires_at, set when it is written.
        IndexModel([("expires_at", ASCENDING)], name="ttl", expireAfterSeconds=0),
    ],
    EVENTS: [
        # _id is "tenant_id:msg_id", so a duplicate message fails on insert.
        IndexModel(
            [("tenant_id", ASCENDING), ("vehicle_id", ASCENDING), ("ts", ASCENDING)],
            name="tenant_vehicle_time",
        ),
        IndexModel(
            [("tenant_id", ASCENDING), ("run_id", ASCENDING), ("ts", ASCENDING)],
            name="tenant_run_time",
        ),
        IndexModel([("expires_at", ASCENDING)], name="ttl", expireAfterSeconds=0),
    ],
    ALERTS: [
        IndexModel(
            [
                ("tenant_id", ASCENDING),
                ("status", ASCENDING),
                ("vehicle_id", ASCENDING),
            ],
            name="tenant_status_vehicle",
        ),
        IndexModel(
            [
                ("tenant_id", ASCENDING),
                ("vehicle_id", ASCENDING),
                ("created_at", ASCENDING),
            ],
            name="tenant_vehicle_created",
        ),
        IndexModel(
            [("tenant_id", ASCENDING), ("created_at", ASCENDING)],
            name="tenant_created",
        ),
    ],
}


def connect(url: str, **kwargs) -> AsyncMongoClient:
    """Client that returns timezone-aware datetimes, so they compare with ours."""
    return AsyncMongoClient(url, tz_aware=True, **kwargs)


async def ensure_indexes(db: AsyncDatabase) -> None:
    """Create any missing indexes. Fails if an existing one has other options."""
    for collection, indexes in INDEXES.items():
        await db[collection].create_indexes(indexes)


class TenantDocuments:
    """Mongo reads and writes for one tenant. Every query includes tenant_id.

    Mongo has no row-level security, so this class is the tenant barrier:
    code outside avdata should not query the collections directly.
    """

    def __init__(self, db: AsyncDatabase, tenant_id: str) -> None:
        if not tenant_id:
            raise ValueError("tenant_id is required")
        self._db = db
        self.tenant_id = tenant_id
        self._vehicles = vehicle_scope()

    def _scoped(self, query: dict) -> dict:
        """Narrow a read to the request's vehicle scope, if it has one."""
        if self._vehicles is None:
            return query
        wanted = query.get("vehicle_id")
        if isinstance(wanted, str):
            allowed = [wanted] if wanted in self._vehicles else []
        else:
            allowed = sorted(self._vehicles)
        return {**query, "vehicle_id": {"$in": allowed}}

    def _own(self, envelope: Envelope) -> None:
        if envelope.tenant_id != self.tenant_id:
            raise ValueError("message belongs to another tenant")

    async def add_telemetry_sample(self, envelope: Envelope) -> bool:
        """Store one sample in its minute bucket. False if msg_id was seen before."""
        self._own(envelope)
        bucket = {
            "tenant_id": self.tenant_id,
            "run_id": envelope.run_id,
            "vehicle_id": envelope.vehicle_id,
            "bucket_start": envelope.ts.replace(second=0, microsecond=0),
        }
        update = {
            "$push": {
                "samples": {"ts": envelope.ts, **envelope.data},
                "msg_ids": envelope.msg_id,
            },
            "$setOnInsert": {
                "expires_at": bucket["bucket_start"] + TELEMETRY_RETENTION
            },
        }
        # Skips buckets that already hold this msg_id. If that leaves no match,
        # the upsert tries to insert the bucket again and hits the unique index.
        for _ in range(2):
            try:
                await self._db[TELEMETRY].update_one(
                    {**bucket, "msg_ids": {"$ne": envelope.msg_id}}, update, upsert=True
                )
                return True
            except DuplicateKeyError:
                seen = await self._db[TELEMETRY].find_one(
                    {**bucket, "msg_ids": envelope.msg_id}, {"_id": 1}
                )
                if seen:
                    return False
                # Another writer created the bucket at the same moment; retry.
        raise RuntimeError(f"could not store telemetry {envelope.msg_id}")

    async def telemetry_samples(
        self,
        vehicle_id: str,
        start: datetime,
        end: datetime,
        run_id: str | None = None,
    ) -> list[dict]:
        """Samples with start <= ts <= end, oldest first."""
        query = {
            "tenant_id": self.tenant_id,
            "vehicle_id": vehicle_id,
            "bucket_start": {
                "$gte": start.replace(second=0, microsecond=0),
                "$lte": end,
            },
        }
        if run_id:
            query["run_id"] = run_id
        samples = []
        async for bucket in self._db[TELEMETRY].find(
            self._scoped(query), {"samples": 1}
        ):
            samples.extend(s for s in bucket["samples"] if start <= s["ts"] <= end)
        samples.sort(key=lambda s: s["ts"])
        return samples

    async def latest_sample(self, vehicle_id: str) -> dict | None:
        """The last sample stored in the vehicle's newest bucket, or None."""
        bucket = await self._db[TELEMETRY].find_one(
            self._scoped({"tenant_id": self.tenant_id, "vehicle_id": vehicle_id}),
            {"samples": {"$slice": -1}, "msg_ids": 0},
            sort=[("bucket_start", DESCENDING)],
        )
        if not bucket or not bucket.get("samples"):
            return None
        return bucket["samples"][0]

    async def add_event(self, envelope: Envelope) -> bool:
        """Store one event. False if msg_id was seen before (same _id)."""
        self._own(envelope)
        try:
            await self._db[EVENTS].insert_one(
                {
                    "_id": f"{self.tenant_id}:{envelope.msg_id}",
                    "tenant_id": self.tenant_id,
                    "vehicle_id": envelope.vehicle_id,
                    "run_id": envelope.run_id,
                    "ts": envelope.ts,
                    "type": envelope.data.get("type"),
                    "data": envelope.data,
                    "expires_at": envelope.ts + EVENT_RETENTION,
                }
            )
        except DuplicateKeyError:
            return False
        return True

    async def events(
        self,
        start: datetime,
        end: datetime,
        vehicle_id: str | None = None,
        run_id: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        """Events with start <= ts <= end, newest first."""
        query: dict = {"tenant_id": self.tenant_id, "ts": {"$gte": start, "$lte": end}}
        if vehicle_id:
            query["vehicle_id"] = vehicle_id
        if run_id:
            query["run_id"] = run_id
        cursor = self._db[EVENTS].find(self._scoped(query)).sort("ts", -1).limit(limit)
        return [_format_event(doc) async for doc in cursor]

    async def events_awaiting_detection(
        self, event_type: str, limit: int = 20
    ) -> list[dict]:
        """Stored events of this type that no detector has analysed, oldest first."""
        query = {
            "tenant_id": self.tenant_id,
            "type": event_type,
            "detection": {"$exists": False},
        }
        cursor = self._db[EVENTS].find(query).sort("ts", ASCENDING).limit(limit)
        return [_format_event(doc) async for doc in cursor]

    async def record_detection(self, event_id: str, detection: dict) -> bool:
        """Attach a detector's result to an event. False if it already has one."""
        result = await self._db[EVENTS].update_one(
            {
                "_id": f"{self.tenant_id}:{event_id}",
                "tenant_id": self.tenant_id,
                "detection": {"$exists": False},
            },
            {"$set": {"detection": detection}},
        )
        return result.modified_count == 1

    async def detections(
        self, event_type: str, since: datetime, limit: int = 500
    ) -> list[dict]:
        """Events of this type that a detector has analysed, newest first."""
        query = {
            "tenant_id": self.tenant_id,
            "type": event_type,
            "ts": {"$gte": since},
            "detection": {"$exists": True},
        }
        cursor = self._db[EVENTS].find(self._scoped(query)).sort("ts", -1).limit(limit)
        return [_format_event(doc) async for doc in cursor]

    async def existing_alert_ids(self, alert_ids: list[str]) -> set[str]:
        """Which of these ids belong to an alert of this tenant."""
        if not alert_ids:
            return set()
        cursor = self._db[ALERTS].find(
            {"tenant_id": self.tenant_id, "alert_id": {"$in": alert_ids}},
            {"alert_id": 1},
        )
        return {doc["alert_id"] async for doc in cursor}

    async def create_alert(
        self,
        *,
        vehicle_id: str,
        alert_type: str,
        severity: str,
        category: str | None = None,
        description: str | None = None,
        status: str = ALERT_STATUS_ACTIVE,
        source: str = "simulator",
        created_at: datetime | None = None,
        alert_id: str | None = None,
        evidence: dict[str, str] | None = None,
        confidence: float | None = None,
        model_version: str | None = None,
        assignee: str | None = None,
        run_id: str | None = None,
        scenario: str | None = None,
    ) -> dict:
        """Create and store a tenant-scoped alert.

        run_id and scenario say which simulation run and scripted scenario the
        alert came from, when the vehicle reported them.
        """
        if not vehicle_id:
            raise ValueError("vehicle_id is required")

        resolved_category, canonical_type = resolve_alert_type(alert_type, category)
        if severity not in ALERT_SEVERITIES:
            raise ValueError(f"unsupported severity: {severity!r}")
        if status not in ALERT_STATUSES:
            raise ValueError(f"unsupported alert status: {status!r}")
        if confidence is not None and not (0.0 <= confidence <= 1.0):
            raise ValueError("confidence must be between 0.0 and 1.0")

        cleaned_description = (
            description.strip() or None if description is not None else None
        )
        cleaned_assignee = assignee.strip() or None if assignee is not None else None
        aid = alert_id or str(uuid.uuid4())
        ts = created_at or datetime.now(UTC)

        # Prefix _id with tenant_id so IDs stay isolated across tenants.
        doc = {
            "_id": f"{self.tenant_id}:{aid}",
            "alert_id": aid,
            "tenant_id": self.tenant_id,
            "vehicle_id": vehicle_id,
            "category": resolved_category,
            "alert_type": canonical_type,
            "severity": severity,
            "status": status,
            "description": cleaned_description,
            "source": source,
            "created_at": ts,
            "version": 1,
            "history": [{"at": ts, "status": status, "source": source}],
        }
        if evidence:
            doc["evidence"] = dict(evidence)
        if confidence is not None:
            doc["confidence"] = round(float(confidence), 4)
        if model_version is not None:
            doc["model_version"] = model_version
        if cleaned_assignee is not None:
            doc["assignee"] = cleaned_assignee
        if run_id:
            doc["run_id"] = run_id
        if scenario:
            doc["scenario"] = scenario
        await self._db[ALERTS].insert_one(doc)
        return _format_alert(doc)

    async def alerts(
        self,
        *,
        vehicle_id: str | None = None,
        status: str | None = None,
        severity: str | None = None,
        category: str | None = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict]:
        """Alerts for this tenant, newest first."""
        query: dict = {"tenant_id": self.tenant_id}
        if vehicle_id:
            query["vehicle_id"] = vehicle_id
        if severity is not None:
            query["severity"] = severity
        if category is not None:
            query["category"] = category

        # active_only restricts to unresolved statuses; RESOLVED and FALSE_ALARM are excluded.
        if status is not None and active_only:
            if status not in ACTIVE_ALERT_STATUSES:
                return []
            query["status"] = status
        elif status is not None:
            query["status"] = status
        elif active_only:
            query["status"] = {"$in": list(ACTIVE_ALERT_STATUSES)}

        cursor = (
            self._db[ALERTS]
            .find(self._scoped(query))
            .sort("created_at", DESCENDING)
            .limit(limit)
        )
        return [_format_alert(doc) async for doc in cursor]

    async def closed_alerts(self, since: datetime, limit: int = 500) -> list[dict]:
        """Alerts resolved or marked a false alarm at or after `since`, newest first."""
        query = {
            "tenant_id": self.tenant_id,
            "status": {"$in": list(RESOLVED_ALERT_STATUSES)},
            "updated_at": {"$gte": since},
        }
        cursor = (
            self._db[ALERTS]
            .find(self._scoped(query))
            .sort("updated_at", DESCENDING)
            .limit(limit)
        )
        return [_format_alert(doc) async for doc in cursor]

    async def alerts_awaiting_notification(
        self, severity: str, since: datetime, limit: int = 50
    ) -> list[dict]:
        """Open alerts of this severity raised at or after `since` that staff
        have not been notified about, oldest first."""
        query = {
            "tenant_id": self.tenant_id,
            "severity": severity,
            "status": {"$in": list(ACTIVE_ALERT_STATUSES)},
            "created_at": {"$gte": since},
            "notified_at": {"$exists": False},
        }
        cursor = self._db[ALERTS].find(query).sort("created_at", ASCENDING).limit(limit)
        return [_format_alert(doc) async for doc in cursor]

    async def mark_notified(self, alert_id: str, when: datetime) -> bool:
        """Record that the alert's notification is being sent. False if another
        notifier already claimed it."""
        result = await self._db[ALERTS].update_one(
            {
                "_id": f"{self.tenant_id}:{alert_id}",
                "tenant_id": self.tenant_id,
                "notified_at": {"$exists": False},
            },
            {"$set": {"notified_at": when}},
        )
        return result.modified_count == 1

    async def clear_notified(self, alert_id: str) -> None:
        """Undo mark_notified after a failed send, so it is tried again."""
        await self._db[ALERTS].update_one(
            {"_id": f"{self.tenant_id}:{alert_id}", "tenant_id": self.tenant_id},
            {"$unset": {"notified_at": ""}},
        )

    async def alert(self, alert_id: str) -> dict | None:
        """Retrieve a single alert for this tenant, or None if not found."""
        if not alert_id:
            return None

        doc = await self._db[ALERTS].find_one(
            self._scoped(
                {"_id": f"{self.tenant_id}:{alert_id}", "tenant_id": self.tenant_id}
            )
        )
        return _format_alert(doc) if doc else None

    async def update_alert_status(
        self,
        alert_id: str,
        status: str,
        *,
        expected_version: int | None = None,
        note: str | None = None,
        assignee: str | None = None,
        strict: bool = False,
        source: str = "api",
    ) -> dict | None:
        """Atomically keep status, first response times and history together.

        Version is optional for existing clients. Same-status retries are no-ops
        unless an assignee change is included. Legacy documents without
        version/history remain readable and updatable.
        """
        if not alert_id:
            return None

        normalized = normalize_alert_status(status)
        cleaned_assignee = assignee.strip() or None if assignee is not None else None
        key = {"_id": f"{self.tenant_id}:{alert_id}", "tenant_id": self.tenant_id}
        for _ in range(3):
            current = await self._db[ALERTS].find_one(key)
            if current is None:
                return None
            version = current.get("version", 0)
            if expected_version is not None and version != expected_version:
                raise AlertConflict("Alert changed; refresh and retry")
            if strict:
                validate_status_transition(current["status"], normalized)
            assignee_changed = assignee is not None and cleaned_assignee != current.get(
                "assignee"
            )
            if current["status"] == normalized and not assignee_changed:
                return _format_alert(current)
            now = datetime.now(UTC)
            changes: dict = {"status": normalized, "updated_at": now}
            if assignee is not None:
                changes["assignee"] = cleaned_assignee
            if normalized == "ACKNOWLEDGED" and not current.get("ack_at"):
                changes["ack_at"] = now
            if normalized in RESOLVED_ALERT_STATUSES and not current.get("resolved_at"):
                changes["resolved_at"] = now
            history_entry: dict = {
                "at": now,
                "from_status": current["status"],
                "status": normalized,
                "source": source,
                "note": note,
            }
            if assignee is not None:
                history_entry["assignee"] = cleaned_assignee
            doc = await self._db[ALERTS].find_one_and_update(
                {
                    **key,
                    "version": version if "version" in current else {"$exists": False},
                },
                {
                    "$set": changes,
                    "$inc": {"version": 1},
                    "$push": {"history": history_entry},
                },
                return_document=ReturnDocument.AFTER,
            )
            if doc:
                return _format_alert(doc)
        raise AlertConflict("Alert changed; refresh and retry")

    async def mark_delivered(self, alert_ids: list[str], when: datetime) -> None:
        """First dashboard-feed API delivery, not a browser-render measurement."""
        if alert_ids:
            await self._db[ALERTS].update_many(
                {
                    "tenant_id": self.tenant_id,
                    "alert_id": {"$in": alert_ids},
                    "first_delivered_at": None,
                },
                {"$set": {"first_delivered_at": when}},
            )

    async def dashboard_records(self, since: datetime) -> tuple[list[dict], list[dict]]:
        """Thin KPI inputs without applying the UI's feed/list pagination cap."""
        base = self._scoped({"tenant_id": self.tenant_id})
        fields = {
            "_id": 0,
            "vehicle_id": 1,
            "severity": 1,
            "status": 1,
            "created_at": 1,
            "updated_at": 1,
            "resolved_at": 1,
        }
        open_rows = [
            row
            async for row in self._db[ALERTS].find(
                {**base, "status": {"$in": list(ACTIVE_ALERT_STATUSES)}}, fields
            )
        ]
        closed_rows = [
            row
            async for row in self._db[ALERTS].find(
                {
                    **base,
                    "status": {"$in": list(RESOLVED_ALERT_STATUSES)},
                    "$or": [
                        {"resolved_at": {"$gte": since}},
                        {"resolved_at": None, "updated_at": {"$gte": since}},
                    ],
                },
                fields,
            )
        ]
        for row in closed_rows:
            row["updated_at"] = row.get("resolved_at") or row["updated_at"]
        return open_rows, closed_rows

    async def open_vehicle_severities(self) -> list[dict]:
        """At most one entry per vehicle/severity, independent of feed length."""
        cursor = await self._db[ALERTS].aggregate(
            [
                {
                    "$match": self._scoped(
                        {
                            "tenant_id": self.tenant_id,
                            "status": {"$in": list(ACTIVE_ALERT_STATUSES)},
                        }
                    )
                },
                {
                    "$group": {
                        "_id": {"vehicle_id": "$vehicle_id", "severity": "$severity"}
                    }
                },
            ]
        )
        return [row["_id"] async for row in cursor]

    async def active_alert_counts(self) -> dict[str, int]:
        """Unresolved/active alert count per vehicle for this tenant."""
        pipeline = [
            {
                "$match": self._scoped(
                    {
                        "tenant_id": self.tenant_id,
                        "status": {"$in": list(ACTIVE_ALERT_STATUSES)},
                    }
                )
            },
            {"$group": {"_id": "$vehicle_id", "count": {"$sum": 1}}},
        ]
        cursor = await self._db[ALERTS].aggregate(pipeline)
        return {doc["_id"]: int(doc["count"]) async for doc in cursor}

    async def history_counts(self) -> dict[str, int]:
        """How many alerts, events, and telemetry buckets this tenant has stored."""
        return {
            name: await self._db[name].count_documents({"tenant_id": self.tenant_id})
            for name in (ALERTS, EVENTS, TELEMETRY)
        }

    async def clear_history(self) -> dict[str, int]:
        """Delete this tenant's alerts, events, and telemetry, and put its alert
        rules back to the defaults. For resetting a demo; returns what was deleted.
        """
        deleted = {}
        for name in (ALERTS, EVENTS, TELEMETRY):
            result = await self._db[name].delete_many({"tenant_id": self.tenant_id})
            deleted[name] = result.deleted_count
        await self._db[ALERT_RULES].delete_one(
            {"_id": self.tenant_id, "tenant_id": self.tenant_id}
        )
        return deleted

    async def get_alert_preferences(self) -> dict:
        """Per-tenant alert subscriptions and minimum confidence thresholds."""
        all_types = [
            entry["type"] for group in ALERT_CATALOG for entry in group["types"]
        ]
        defaults = {
            "enabled_types": {alert_type: True for alert_type in all_types},
            "min_confidence": {alert_type: 0.0 for alert_type in all_types},
        }
        stored = await self._db[ALERT_RULES].find_one(
            {"_id": self.tenant_id, "tenant_id": self.tenant_id}
        )
        if not stored:
            return {"tenant_id": self.tenant_id, **defaults, "updated_at": None}
        enabled = {**defaults["enabled_types"], **stored.get("enabled_types", {})}
        thresholds = {
            **defaults["min_confidence"],
            **stored.get("min_confidence", {}),
        }
        return {
            "tenant_id": self.tenant_id,
            "enabled_types": enabled,
            "min_confidence": thresholds,
            "updated_at": stored.get("updated_at"),
        }

    async def update_alert_preferences(
        self,
        *,
        enabled_types: dict[str, bool] | None = None,
        min_confidence: dict[str, float] | None = None,
    ) -> dict:
        """Validate and persist per-tenant alert type toggles and confidence cutoffs."""
        current = await self.get_alert_preferences()
        next_enabled = dict(current["enabled_types"])
        next_thresholds = dict(current["min_confidence"])

        if enabled_types:
            for raw_type, flag in enabled_types.items():
                _, canonical = resolve_alert_type(raw_type)
                next_enabled[canonical] = bool(flag)
        if min_confidence:
            for raw_type, threshold in min_confidence.items():
                _, canonical = resolve_alert_type(raw_type)
                value = float(threshold)
                if not (0.0 <= value <= 1.0):
                    raise ValueError(
                        "min_confidence values must be between 0.0 and 1.0"
                    )
                next_thresholds[canonical] = round(value, 4)

        now = datetime.now(UTC)
        await self._db[ALERT_RULES].update_one(
            {"_id": self.tenant_id, "tenant_id": self.tenant_id},
            {
                "$set": {
                    "tenant_id": self.tenant_id,
                    "enabled_types": next_enabled,
                    "min_confidence": next_thresholds,
                    "updated_at": now,
                }
            },
            upsert=True,
        )
        return {
            "tenant_id": self.tenant_id,
            "enabled_types": next_enabled,
            "min_confidence": next_thresholds,
            "updated_at": now,
        }

    async def is_alert_enabled(
        self, alert_type: str, confidence: float | None = None
    ) -> bool:
        """True when this tenant accepts the alert type and meets its confidence floor."""
        _, canonical = resolve_alert_type(alert_type)
        prefs = await self.get_alert_preferences()
        if not prefs["enabled_types"].get(canonical, True):
            return False
        threshold = prefs["min_confidence"].get(canonical, 0.0)
        return confidence is None or confidence >= threshold


def _format_event(doc: dict) -> dict:
    return {
        "event_id": doc["_id"].split(":", 1)[1],
        "vehicle_id": doc["vehicle_id"],
        "run_id": doc["run_id"],
        "ts": doc["ts"],
        "type": doc["type"],
        "data": doc["data"],
        "detection": doc.get("detection"),
    }


def _format_alert(doc: dict) -> dict:
    return {
        "alert_id": doc["alert_id"],
        "tenant_id": doc["tenant_id"],
        "vehicle_id": doc["vehicle_id"],
        "category": doc["category"],
        "alert_type": doc["alert_type"],
        "severity": doc["severity"],
        "status": doc["status"],
        "description": doc.get("description"),
        "source": doc.get("source"),
        "evidence": doc.get("evidence"),
        "confidence": doc.get("confidence"),
        "model_version": doc.get("model_version"),
        "assignee": doc.get("assignee"),
        "run_id": doc.get("run_id"),
        "scenario": doc.get("scenario"),
        "created_at": doc["created_at"],
        "version": doc.get("version", 0),
        "history": doc.get("history", []),
        "ack_at": doc.get("ack_at"),
        "resolved_at": doc.get("resolved_at"),
        "first_delivered_at": doc.get("first_delivered_at"),
        "updated_at": doc.get("updated_at"),
    }


async def main() -> None:
    url, name = os.environ.get("MONGO_URL"), os.environ.get("MONGO_DB")
    if not url or not name:
        raise SystemExit(
            "MONGO_URL and MONGO_DB must be set."
            " Run: uv run --env-file .env python -m avdata.mongo"
        )
    client = connect(url)
    try:
        db = client[name]
        await ensure_indexes(db)
        for collection in INDEXES:
            indexes = await db[collection].index_information()
            print(f"{name}.{collection}: {', '.join(sorted(indexes))}")
    finally:
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())

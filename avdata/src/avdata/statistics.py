"""Tenant-scoped reporting over the platform's canonical MongoDB alerts.

No copied fleet, synthetic history, separate database, or rollup worker.
"""

from datetime import datetime

from avdata.alerts import ACTIVE_ALERT_STATUSES, RESOLVED_ALERT_STATUSES
from avdata.mongo import ALERTS, TenantDocuments


async def alert_statistics(
    docs: TenantDocuments, start: datetime, end: datetime, bucket: str, group_by: str
) -> dict:
    match = docs._scoped(
        {"tenant_id": docs.tenant_id, "created_at": {"$gte": start, "$lt": end}}
    )
    collection = docs._db[ALERTS]

    async def aggregate(stages):
        return [
            row
            async for row in await collection.aggregate([{"$match": match}, *stages])
        ]

    def count_if(condition):
        return {"$sum": {"$cond": [condition, 1, 0]}}

    def elapsed(field):
        # Legacy records without timestamps contribute no latency sample.
        return {
            "$cond": [
                {"$gte": [f"${field}", "$created_at"]},
                {"$divide": [{"$subtract": [f"${field}", "$created_at"]}, 1000]},
                None,
            ]
        }

    summary_rows = await aggregate(
        [
            {
                "$group": {
                    "_id": None,
                    "total": {"$sum": 1},
                    "open": count_if({"$in": ["$status", list(ACTIVE_ALERT_STATUSES)]}),
                    "closed": count_if(
                        {"$in": ["$status", list(RESOLVED_ALERT_STATUSES)]}
                    ),
                    "false_alarms": count_if({"$eq": ["$status", "FALSE_ALARM"]}),
                    "mean_ack_s": {"$avg": elapsed("ack_at")},
                    "mean_resolve_s": {
                        "$avg": {
                            "$cond": [
                                {"$eq": ["$status", "RESOLVED"]},
                                elapsed("resolved_at"),
                                None,
                            ]
                        }
                    },
                    "mean_api_delivery_s": {"$avg": elapsed("first_delivered_at")},
                    "delivery_samples": count_if(
                        {"$gte": ["$first_delivered_at", "$created_at"]}
                    ),
                }
            }
        ]
    )
    summary = (
        summary_rows[0]
        if summary_rows
        else {
            "total": 0,
            "open": 0,
            "closed": 0,
            "false_alarms": 0,
            "mean_ack_s": None,
            "mean_resolve_s": None,
            "mean_api_delivery_s": None,
            "delivery_samples": 0,
        }
    )
    summary.pop("_id", None)
    summary["false_alarm_rate"] = (
        summary["false_alarms"] / summary["closed"] if summary["closed"] else None
    )
    formats = {
        "minute": "%Y-%m-%dT%H:%M:00Z",
        "hour": "%Y-%m-%dT%H:00:00Z",
        "day": "%Y-%m-%dT00:00:00Z",
    }
    series = await aggregate(
        [
            {
                "$group": {
                    "_id": {
                        "ts": {
                            "$dateToString": {
                                "format": formats[bucket],
                                "date": "$created_at",
                                "timezone": "UTC",
                            }
                        },
                        "group": "$alert_type" if group_by == "type" else "$severity",
                    },
                    "count": {"$sum": 1},
                }
            },
            {"$sort": {"_id.ts": 1, "_id.group": 1}},
        ]
    )
    by_type = await aggregate(
        [
            {
                "$group": {
                    "_id": "$alert_type",
                    "total": {"$sum": 1},
                    "closed": count_if(
                        {"$in": ["$status", list(RESOLVED_ALERT_STATUSES)]}
                    ),
                    "false_alarms": count_if({"$eq": ["$status", "FALSE_ALARM"]}),
                }
            },
            {"$sort": {"_id": 1}},
        ]
    )
    cells = await aggregate(
        [
            {
                "$group": {
                    "_id": {
                        "day": {"$dayOfWeek": "$created_at"},
                        "hour": {"$hour": "$created_at"},
                    },
                    "count": {"$sum": 1},
                }
            }
        ]
    )
    grid = [[0] * 24 for _ in range(7)]
    for cell in cells:
        grid[(cell["_id"]["day"] + 5) % 7][cell["_id"]["hour"]] = cell["count"]
    return {
        "summary": summary,
        "series": [{**r["_id"], "count": r["count"]} for r in series],
        "by_type": [{"type": r.pop("_id"), **r} for r in by_type],
        "heatmap": {
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            "grid": grid,
        },
    }


async def export_alerts(docs: TenantDocuments, start: datetime, end: datetime):
    """Stream every authorized matching row; do not reuse the paged alert list."""
    query = docs._scoped(
        {"tenant_id": docs.tenant_id, "created_at": {"$gte": start, "$lt": end}}
    )
    projection = {
        "_id": 0,
        **dict.fromkeys(
            [
                "alert_id",
                "vehicle_id",
                "alert_type",
                "severity",
                "status",
                "created_at",
                "ack_at",
                "resolved_at",
                "source",
                "description",
            ],
            1,
        ),
    }
    async for row in docs._db[ALERTS].find(query, projection).sort("created_at", 1):
        yield row

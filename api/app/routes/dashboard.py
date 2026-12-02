"""Fleet overview for the system dashboard: status tiles and the open-alert feed.

The tiles and their colour thresholds follow the system dashboard design on
the vla_dashboard_andres branch.
"""

from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from app.auth import current_tenant
from app.routes.vehicles import vehicles_with_status
from avdata.alerts import ALERT_STATUS_ACKNOWLEDGED
from avdata.connectivity import ONLINE, STALE
from avdata.mongo import TenantDocuments
from avdata.postgres import tenant_transaction

router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])

Tenant = Annotated[str, Depends(current_tenant)]
WINDOW = timedelta(hours=24)
FEED_LIMIT = 20
OPEN_ALERT_LIMIT = 500
# Open alerts in these statuses already have a member of staff responding.
RESPONDED = {ALERT_STATUS_ACKNOWLEDGED, "DISPATCHED"}
# A high-severity alert left unacknowledged this long turns its tile critical.
UNACKNOWLEDGED_CRITICAL_AFTER_S = 60


@router.get("/summary")
async def summary(request: Request, tenant_id: Tenant) -> dict:
    """Status tiles for the caller's tenant, plus its newest open alerts."""
    async with tenant_transaction(request.app.state.engine, tenant_id) as conn:
        as_of, vehicles = await vehicles_with_status(conn)
    docs = TenantDocuments(request.app.state.mongo_db, tenant_id)
    open_alerts = await docs.alerts(active_only=True, limit=OPEN_ALERT_LIMIT)
    closed_alerts = await docs.closed_alerts(as_of - WINDOW)
    return {
        "tenant_id": tenant_id,
        "as_of": as_of,
        "window_hours": int(WINDOW.total_seconds() // 3600),
        "tiles": build_tiles(as_of, vehicles, open_alerts, closed_alerts),
        "recent_alerts": open_alerts[:FEED_LIMIT],
    }


def build_tiles(
    as_of: datetime,
    vehicles: list[dict],
    open_alerts: list[dict],
    closed_alerts: list[dict],
) -> list[dict]:
    """The four tiles. Each has a level: good, warning, critical, or neutral."""
    statuses = [vehicle["status"] for vehicle in vehicles]
    online, stale, total = statuses.count(ONLINE), statuses.count(STALE), len(statuses)

    since = as_of - WINDOW
    raised = sum(a["created_at"] >= since for a in open_alerts + closed_alerts)

    waiting = [
        a
        for a in open_alerts
        if a["severity"] == "high" and a["status"] not in RESPONDED
    ]
    oldest_s = max(
        (round((as_of - a["created_at"]).total_seconds()) for a in waiting), default=0
    )
    oldest_s = max(oldest_s, 0)

    durations = [
        (a["updated_at"] - a["created_at"]).total_seconds() for a in closed_alerts
    ]
    mean_s = round(sum(durations) / len(durations)) if durations else None

    hours = int(WINDOW.total_seconds() // 3600)
    return [
        {
            "key": "vehicles_online",
            "label": "Vehicles online",
            "value": online,
            "total": total,
            "detail": f"{stale} stale · {total - online - stale} offline",
            "level": online_level(online, total),
        },
        {
            "key": "open_alerts",
            "label": "Open alerts",
            "value": len(open_alerts),
            "detail": f"{raised} raised in the last {hours} h",
            "level": "neutral",
        },
        {
            "key": "high_unacknowledged",
            "label": "High severity, unacknowledged",
            "value": len(waiting),
            "detail": f"oldest {oldest_s} s" if waiting else "none waiting",
            "level": unacknowledged_level(len(waiting), oldest_s),
        },
        {
            "key": "mean_time_to_resolve_s",
            "label": "Mean time to resolve",
            "value": mean_s,
            "unit": "s",
            "detail": f"{len(closed_alerts)} closed in the last {hours} h",
            "level": "neutral",
        },
    ]


def online_level(online: int, total: int) -> str:
    if total == 0:
        return "neutral"
    share = online / total
    if share >= 0.95:
        return "good"
    return "warning" if share >= 0.80 else "critical"


def unacknowledged_level(waiting: int, oldest_s: int) -> str:
    if waiting == 0:
        return "good"
    return "warning" if oldest_s <= UNACKNOWLEDGED_CRITICAL_AFTER_S else "critical"

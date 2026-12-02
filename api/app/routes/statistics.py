"""Dashboard reports and CSV export over the shared alert repository."""

import csv
import io
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.auth import current_tenant
from avdata.mongo import TenantDocuments
from avdata.statistics import alert_statistics, export_alerts

router = APIRouter(prefix="/api/v1/stats", tags=["statistics"])
Tenant = Annotated[str, Depends(current_tenant)]


def report_range(
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
) -> tuple[datetime, datetime]:
    end = (
        end.replace(tzinfo=UTC) if end and end.tzinfo is None else end
    ) or datetime.now(UTC)
    start = (
        start.replace(tzinfo=UTC) if start and start.tzinfo is None else start
    ) or end - timedelta(days=7)
    if start >= end or end - start > timedelta(days=400):
        raise HTTPException(422, "Use from < to and a range of at most 400 days")
    return start, end


Range = Annotated[tuple[datetime, datetime], Depends(report_range)]


@router.get("/alerts")
async def statistics(
    request: Request,
    tenant_id: Tenant,
    window: Range,
    bucket: Literal["auto", "minute", "hour", "day"] = "auto",
    group_by: Literal["type", "severity"] = "type",
):
    start, end = window
    seconds = (end - start).total_seconds()
    if bucket == "auto":
        bucket = (
            "minute" if seconds <= 43200 else "hour" if seconds <= 2592000 else "day"
        )
    if seconds / {"minute": 60, "hour": 3600, "day": 86400}[bucket] > 1500:
        raise HTTPException(
            422, "Choose a larger bucket or a shorter range (maximum 1500 buckets)"
        )
    data = await alert_statistics(
        TenantDocuments(request.app.state.mongo_db, tenant_id),
        start,
        end,
        bucket,
        group_by,
    )
    return {
        "tenant_id": tenant_id,
        "from": start,
        "to": end,
        "timezone": "UTC",
        "bucket": bucket,
        "group_by": group_by,
        **data,
    }


CSV_FIELDS = [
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
]


@router.get("/alerts.csv")
async def download_csv(request: Request, tenant_id: Tenant, window: Range):
    start, end = window
    docs = TenantDocuments(request.app.state.mongo_db, tenant_id)

    async def chunks():
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
        writer.writeheader()
        yield buffer.getvalue()
        async for row in export_alerts(docs, start, end):
            buffer.seek(0)
            buffer.truncate()
            safe = {}
            for key in CSV_FIELDS:
                value = row.get(key)
                value = (
                    value.isoformat()
                    if isinstance(value, datetime)
                    else str(value or "")
                )
                # Spreadsheet programs otherwise evaluate user text as formulas.
                safe[key] = (
                    "'" + value
                    if value.lstrip().startswith(("=", "+", "-", "@"))
                    else value
                )
            writer.writerow(safe)
            yield buffer.getvalue()

    return StreamingResponse(
        chunks(),
        media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="alerts.csv"',
            "Cache-Control": "no-store",
        },
    )

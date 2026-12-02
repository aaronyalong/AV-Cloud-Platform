"""Service health and tenant usage using real probes and the shared stores."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import text

from app.auth import current_tenant
from app.routes.health import _check
from avdata.postgres import tenant_transaction

router = APIRouter(prefix="/api/v1/system", tags=["system"])


@router.get("/health")
async def system_health(
    request: Request,
    response: Response,
    tenant_id: Annotated[str, Depends(current_tenant)],
):
    usage = None

    async def postgres():
        nonlocal usage
        async with tenant_transaction(request.app.state.engine, tenant_id) as conn:
            row = (
                (
                    await conn.execute(
                        text("""
                SELECT (SELECT count(*) FROM vehicle) AS vehicles,
                       (SELECT count(*) FROM managed_sensor) AS sensors,
                       (SELECT max(last_heartbeat_at) FROM iot_device) AS last_heartbeat_at
            """)
                    )
                )
                .mappings()
                .one()
            )
            usage = dict(row)

    async def mongo():
        await request.app.state.mongo_db.command("ping")

    checks = {"postgres": await _check(postgres), "mongo": await _check(mongo)}
    healthy = all(value == "ok" for value in checks.values())
    if not healthy:
        response.status_code = 503
    response.headers["Cache-Control"] = "no-store"
    return {
        "tenant_id": tenant_id,
        "as_of": datetime.now(UTC),
        "status": "ok" if healthy else "unavailable",
        "checks": checks,
        "usage": usage,
        "api": request.app.state.metrics.snapshot(tenant_id),
        "mode": "local components (also used by the single-EC2 demo)",
        "integrations": {
            "carla": "not connected",
            "audio_inference": "not connected",
            "messaging": "in-process queue",
            "authentication": "demo headers",
        },
    }

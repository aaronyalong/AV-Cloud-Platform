"""Service health and tenant usage using real probes and the shared stores."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pymongo.errors import PyMongoError
from sqlalchemy import text

from app.auth import current_tenant
from app.routes.health import _check
from avdata.models import ModelRegistry
from avdata.postgres import tenant_transaction

router = APIRouter(prefix="/api/v1/system", tags=["system"])
AUDIO_MODEL = "audio-hazard"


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

    async def audio_model() -> str:
        registry = ModelRegistry(request.app.state.mongo_db)
        try:
            deployed = await registry.deployed(AUDIO_MODEL)
        except PyMongoError:
            return "unavailable"
        if deployed is None:
            return "no model deployed"
        return f"{AUDIO_MODEL} {deployed['version']} deployed"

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
            "carla": "vehicle agents send to /internal/v1/ingest",
            "audio_inference": await audio_model(),
            "messaging": "in-process queue",
            "authentication": "demo headers",
        },
    }

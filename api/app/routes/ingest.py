"""Internal HTTP ingest endpoint for external vehicle or CARLA agents."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from app.auth import current_tenant
from avdata.ingest import MessageIngestor

router = APIRouter(prefix="/internal/v1", tags=["ingest"])

Tenant = Annotated[str, Depends(current_tenant)]


@router.post("/ingest", status_code=202)
async def ingest_envelope(
    request: Request, tenant_id: Tenant, message: dict
) -> dict:
    """Validate and process one Envelope JSON message for the caller's tenant."""
    if message.get("tenant_id") != tenant_id:
        raise HTTPException(403, "message tenant_id must match X-Tenant-Id")

    ingestor = MessageIngestor(request.app.state.engine, request.app.state.mongo_db)
    outcome = await ingestor.handle(message)
    if outcome == "rejected":
        raise HTTPException(422, "message rejected (invalid payload or unknown vehicle)")
    return {"msg_id": message.get("msg_id"), "outcome": outcome}

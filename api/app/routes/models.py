"""Model deployment: the registered versions of each detection model, which
one is in use, and what the deployed model has been hearing.

The registry is platform data, shared by every tenant. The detections are the
caller's tenant's own.
"""

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app.auth import PERMISSIONS, User, current_tenant, current_user
from avdata.messages import scenario_name
from avdata.models import AlreadyDeployed, ModelRegistry, UnknownModelVersion
from avdata.mongo import TenantDocuments

router = APIRouter(prefix="/api/v1/models", tags=["models"])

Tenant = Annotated[str, Depends(current_tenant)]
SignedIn = Annotated[User | None, Depends(current_user)]
AUDIO_EVENT = "audio_clip"
BACKGROUND = "background"
HISTORY_LIMIT = 10
# Only the newest detections are counted, which is plenty for one day of a demo.
COUNT_LIMIT = 2000


class DeployRequest(BaseModel):
    version: str = Field(min_length=1, max_length=32)
    note: str | None = Field(default=None, max_length=300)


@router.get("")
async def list_models(request: Request, _tenant_id: Tenant, user: SignedIn) -> dict:
    """Every model's versions with how each was measured, the deployed
    version, and the deployment history."""
    registry = ModelRegistry(request.app.state.mongo_db)
    models = []
    for name in await registry.models():
        deployed = await registry.deployed(name)
        versions = await registry.versions(name)
        for version in versions:
            version["deployed"] = bool(
                deployed and deployed["version"] == version["version"]
            )
        models.append(
            {
                "model": name,
                "deployed": deployed,
                "versions": versions,
                "deployments": await registry.deployments(name, HISTORY_LIMIT),
            }
        )
    return {
        "as_of": datetime.now(UTC),
        "models": models,
        "can_deploy": user is None or "models:deploy" in PERMISSIONS[user.role],
    }


@router.post("/{model}/deployments", status_code=201)
async def deploy_version(
    request: Request,
    _tenant_id: Tenant,
    user: SignedIn,
    model: str,
    body: DeployRequest,
) -> dict:
    """Put a registered version into use, for every tenant. The detection
    worker switches to it on its next poll. Rolling back is deploying the
    earlier version."""
    registry = ModelRegistry(request.app.state.mongo_db)
    deployed_by = user.email if user else "signed-out demo user"
    try:
        return await registry.deploy(model, body.version, deployed_by, body.note)
    except UnknownModelVersion as error:
        raise HTTPException(404, str(error)) from None
    except AlreadyDeployed as error:
        raise HTTPException(409, str(error)) from None


@router.get("/detections")
async def list_detections(
    request: Request,
    tenant_id: Tenant,
    hours: Annotated[int, Query(ge=1, le=168)] = 24,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
) -> dict:
    """What the audio model heard in this tenant's clips: totals for each
    model version over the window, and the newest results."""
    as_of = datetime.now(UTC)
    docs = TenantDocuments(request.app.state.mongo_db, tenant_id)
    events = await docs.detections(
        AUDIO_EVENT, as_of - timedelta(hours=hours), COUNT_LIMIT
    )
    alerted = await docs.existing_alert_ids([event["event_id"] for event in events])

    totals: dict[str, Counter[str]] = {}
    for event in events:
        detection = event["detection"]
        count = totals.setdefault(
            detection.get("model_version") or "unknown", Counter()
        )
        count["clips"] += 1
        if detection.get("label") not in (None, BACKGROUND):
            count["hazards"] += 1
        if event["event_id"] in alerted:
            count["alerts"] += 1

    return {
        "as_of": as_of,
        "hours": hours,
        "by_version": [
            {"version": version, "clips": 0, "hazards": 0, "alerts": 0, **count}
            for version, count in sorted(totals.items())
        ],
        "recent": [
            {
                "event_id": event["event_id"],
                "ts": event["ts"],
                "vehicle_id": event["vehicle_id"],
                "run_id": event["run_id"],
                "scenario": scenario_name(event["data"]),
                "label": event["detection"].get("label"),
                "confidence": event["detection"].get("confidence"),
                "error": event["detection"].get("error"),
                "model_version": event["detection"].get("model_version"),
                "audio": _audio_key(event),
                "alert_raised": event["event_id"] in alerted,
            }
            for event in events[:limit]
        ],
    }


def _audio_key(event: dict) -> str | None:
    evidence = event["data"].get("evidence")
    key = evidence.get("audio") if isinstance(evidence, dict) else None
    return key if isinstance(key, str) else None

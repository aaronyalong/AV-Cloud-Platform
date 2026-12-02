"""Short-lived download links for media files (camera frames, audio clips).

The API authorizes the key before issuing a link: its tenant must be the
caller's, and its vehicle must be visible to the caller through RLS.
"""

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from app.auth import current_tenant
from app.routes.vehicles import require_vehicle
from avdata.media import MediaKey, MediaKeyError

router = APIRouter(tags=["media"])

Tenant = Annotated[str, Depends(current_tenant)]
URL_LIFETIME_S = 300
MAX_UPLOAD_BYTES = 10 * 1024 * 1024


@router.put("/api/v1/media/upload", status_code=201)
async def upload_media(request: Request, tenant_id: Tenant, key: str) -> dict:
    """Store an audio clip or camera frame in the media store."""
    try:
        media_key = MediaKey.parse(key)
    except MediaKeyError as error:
        raise HTTPException(422, str(error)) from None
    if media_key.tenant_id != tenant_id:
        raise HTTPException(404, "media not found")
    await require_vehicle(request, tenant_id, media_key.vehicle_id)
    data = await request.body()
    if not data:
        raise HTTPException(422, "media payload must not be empty")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "media payload exceeds 10 MiB limit")
    store = request.app.state.media_store
    await asyncio.to_thread(store.save_bytes, tenant_id, str(media_key), data)
    return {"key": str(media_key), "size_bytes": len(data)}


@router.get("/api/v1/media/download-url")
async def download_url(request: Request, tenant_id: Tenant, key: str) -> dict:
    try:
        media_key = MediaKey.parse(key)
    except MediaKeyError as error:
        raise HTTPException(422, str(error)) from None
    # Another tenant's key looks exactly like a missing file.
    if media_key.tenant_id != tenant_id:
        raise HTTPException(404, "media not found")
    await require_vehicle(request, tenant_id, media_key.vehicle_id)
    url = request.app.state.media_store.download_url(tenant_id, key, URL_LIFETIME_S)
    return {"key": key, "url": url, "expires_in_s": URL_LIFETIME_S}


@router.get("/local-media/{key:path}", include_in_schema=False)
async def local_media(
    request: Request, key: str, expires: int, signature: str
) -> FileResponse:
    """Serves a signed link, standing in for S3. No tenant header: the
    signature is the permission, as with a presigned URL."""
    store = request.app.state.media_store
    if not hasattr(store, "verified_path"):  # with S3, links go straight to S3
        raise HTTPException(404, "media not found")
    path = store.verified_path(key, expires, signature)
    if path is None:
        raise HTTPException(403, "link is invalid or has expired")
    if not path.is_file():
        raise HTTPException(404, "media not found")
    return FileResponse(path)

"""FastAPI application.

Run locally: uv run --env-file .env uvicorn app.main:app --reload
"""

import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import create_async_engine

from app.auth import enforce_permissions
from app.config import Settings
from app.metrics import ApiMetrics
from app.routes import (
    alerts,
    auth,
    commands,
    dashboard,
    devices,
    health,
    ingest,
    media,
    models,
    statistics,
    system,
    vehicles,
)
from avdata import mongo as avmongo
from avdata.media import open_media_store


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create database clients once at startup. Neither connects until first use."""
    settings = Settings()
    engine = create_async_engine(settings.app_database_url, pool_pre_ping=True)
    mongo = avmongo.connect(settings.mongo_url)
    app.state.engine = engine
    app.state.mongo_db = mongo[settings.mongo_db]
    app.state.metrics = ApiMetrics()
    signing_key = settings.media_signing_key or secrets.token_hex(32)
    app.state.media_store = open_media_store(
        settings.media_dir,
        signing_key.encode(),
        settings.media_bucket,
        settings.aws_region,
    )
    app.state.auth_key = (settings.auth_signing_key or secrets.token_hex(32)).encode()
    app.state.auth_required = settings.auth_required
    try:
        yield
    finally:
        await engine.dispose()
        await mongo.close()


app = FastAPI(
    title="AV Cloud Platform API",
    lifespan=lifespan,
    dependencies=[Depends(enforce_permissions)],
)
app.include_router(health.router)
app.include_router(auth.router)
app.include_router(vehicles.router)
app.include_router(dashboard.router)
app.include_router(alerts.router)
app.include_router(commands.router)
app.include_router(ingest.router)
app.include_router(media.router)
app.include_router(devices.router)
app.include_router(statistics.router)
app.include_router(system.router)
app.include_router(models.router)


@app.middleware("http")
async def measure_api(request, call_next):
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        tenant = request.headers.get("X-Tenant-Id")
        if (
            tenant
            and request.url.path.startswith("/api/v1/")
            and not request.url.path.endswith(".csv")
        ):
            request.app.state.metrics.record(
                tenant, (time.perf_counter() - started) * 1000, status
            )


@app.get("/statistics", include_in_schema=False)
async def statistics_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "statistics.html")


@app.get("/system-health", include_in_schema=False)
async def system_health_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "static" / "system-health.html")


@app.get("/models", include_in_schema=False)
async def models_page() -> FileResponse:
    """Model deployment: versions, accuracy, the deployed one, and detections."""
    return FileResponse(Path(__file__).parent / "static" / "models.html")


@app.get("/devices", include_in_schema=False)
async def device_console() -> FileResponse:
    """The local sensor inventory and configuration console."""
    return FileResponse(Path(__file__).parent / "static" / "devices.html")


STATIC_DIR = Path(__file__).parent / "static"
app.mount("/assets", StaticFiles(directory=STATIC_DIR), name="assets")
INDEX_HTML = STATIC_DIR / "index.html"
ALERTS_HTML = STATIC_DIR / "alerts.html"
ALERT_SIMULATOR_HTML = STATIC_DIR / "alert-simulator.html"
DASHBOARD_HTML = STATIC_DIR / "dashboard.html"


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    """The fleet dashboard: one static page that calls the API."""
    return FileResponse(INDEX_HTML)


@app.get("/dashboard", include_in_schema=False)
async def dashboard_page() -> FileResponse:
    """The system dashboard: status tiles, the fleet map, and the live alert feed."""
    return FileResponse(DASHBOARD_HTML)


@app.get("/login", include_in_schema=False)
async def login_page() -> FileResponse:
    """The sign-in page: pick a demo user."""
    return FileResponse(STATIC_DIR / "login.html")


@app.get("/alerts", include_in_schema=False)
async def alerts_page() -> FileResponse:
    """The alert management page for reviewing and resolving active alerts."""
    return FileResponse(ALERTS_HTML)


@app.get("/alert-simulator", include_in_schema=False)
async def alert_simulator() -> FileResponse:
    """The alert simulator page for generating test alerts during demos."""
    return FileResponse(ALERT_SIMULATOR_HTML)

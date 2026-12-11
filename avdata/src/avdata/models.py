"""The model registry: the versions of a detection model, and which one is deployed.

A worker registers the versions it can run, with how each was measured.
Deploying a version adds a record to an append-only history; the newest record
says which version is in use. Rolling back is deploying the earlier version.

This is platform data, not tenant data: one deployment serves every tenant,
and nothing here describes a tenant, vehicle, or run. It is the one part of
avdata that is not scoped to a tenant.
"""

from datetime import UTC, datetime

from pymongo import DESCENDING
from pymongo.asynchronous.database import AsyncDatabase

MODEL_VERSIONS = "model_versions"
MODEL_DEPLOYMENTS = "model_deployments"


class UnknownModelVersion(LookupError):
    """No such version of the model has been registered."""


class AlreadyDeployed(ValueError):
    """The version is the one already in use."""


class ModelRegistry:
    def __init__(self, db: AsyncDatabase) -> None:
        self._db = db

    async def register(
        self,
        model: str,
        version: str,
        *,
        description: str,
        classes: list[str],
        hazards: list[dict],
        metrics: dict,
    ) -> None:
        """Record a version, or update what is recorded about it.

        hazards lists the alert each sound raises: sound, alert_type, severity.
        """
        await self._db[MODEL_VERSIONS].update_one(
            {"_id": f"{model}:{version}"},
            {
                "$set": {
                    "model": model,
                    "version": version,
                    "description": description,
                    "classes": classes,
                    "hazards": hazards,
                    "metrics": metrics,
                },
                "$setOnInsert": {"registered_at": datetime.now(UTC)},
            },
            upsert=True,
        )

    async def models(self) -> list[str]:
        return sorted(await self._db[MODEL_VERSIONS].distinct("model"))

    async def versions(self, model: str) -> list[dict]:
        """The model's registered versions, oldest version number first."""
        docs = await self._db[MODEL_VERSIONS].find({"model": model}).to_list()
        docs.sort(key=lambda doc: _version_key(doc["version"]))
        return [_without_id(doc) for doc in docs]

    async def deployed(self, model: str) -> dict | None:
        """The newest deployment record, or None before the first deployment."""
        doc = await self._db[MODEL_DEPLOYMENTS].find_one(
            {"model": model}, sort=[("deployed_at", DESCENDING), ("_id", DESCENDING)]
        )
        return _without_id(doc) if doc else None

    async def deployments(self, model: str, limit: int = 20) -> list[dict]:
        """The deployment history, newest first."""
        cursor = (
            self._db[MODEL_DEPLOYMENTS]
            .find({"model": model})
            .sort([("deployed_at", DESCENDING), ("_id", DESCENDING)])
            .limit(limit)
        )
        return [_without_id(doc) async for doc in cursor]

    async def deploy(
        self, model: str, version: str, deployed_by: str, note: str | None = None
    ) -> dict:
        """Put a registered version into use. The detector picks it up itself."""
        known = await self._db[MODEL_VERSIONS].find_one({"_id": f"{model}:{version}"})
        if known is None:
            raise UnknownModelVersion(f"{model} {version} is not registered")
        current = await self.deployed(model)
        if current and current["version"] == version:
            raise AlreadyDeployed(f"{model} {version} is already deployed")
        record = {
            "model": model,
            "version": version,
            "previous_version": current["version"] if current else None,
            "deployed_at": datetime.now(UTC),
            "deployed_by": deployed_by,
            "note": (note or "").strip() or None,
        }
        await self._db[MODEL_DEPLOYMENTS].insert_one(dict(record))
        return record


def _version_key(version: str) -> list[int]:
    return [int(part) if part.isdigit() else 0 for part in version.split(".")]


def _without_id(doc: dict) -> dict:
    return {key: value for key, value in doc.items() if key != "_id"}

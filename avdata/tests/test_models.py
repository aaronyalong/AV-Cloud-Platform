"""The model registry: versions, the deployed one, and the deployment history."""

import pytest
from pymongo import AsyncMongoClient

from avdata.models import AlreadyDeployed, ModelRegistry, UnknownModelVersion

pytestmark = pytest.mark.anyio

MODEL = "audio-hazard"


@pytest.fixture
async def registry(mongo_url):
    client = AsyncMongoClient(mongo_url, tz_aware=True)
    await client.drop_database("av_test")
    yield ModelRegistry(client["av_test"])
    await client.close()


async def register(registry, version: str, **changes) -> None:
    details = {
        "description": f"Version {version}",
        "classes": ["background", "siren"],
        "hazards": [
            {
                "sound": "siren",
                "alert_type": "Emergency Audio Detected",
                "severity": "high",
            }
        ],
        "metrics": {"test_accuracy": 0.9},
    }
    await registry.register(MODEL, version, **{**details, **changes})


async def test_versions_are_listed_in_order_and_registered_once(registry):
    assert await registry.models() == []
    for version in ("2.0", "1.0", "10.0"):
        await register(registry, version)
    (first, _, last) = await registry.versions(MODEL)
    assert (first["version"], last["version"]) == ("1.0", "10.0")
    assert first["hazards"][0]["alert_type"] == "Emergency Audio Detected"
    assert "_id" not in first

    # Registering again updates the details and keeps when it was first seen.
    await register(registry, "1.0", description="Retrained")
    again = (await registry.versions(MODEL))[0]
    assert again["description"] == "Retrained"
    assert again["registered_at"] == first["registered_at"]
    assert len(await registry.versions(MODEL)) == 3
    assert await registry.models() == [MODEL]


async def test_the_newest_deployment_is_the_one_in_use(registry):
    await register(registry, "1.0")
    await register(registry, "2.0")
    assert await registry.deployed(MODEL) is None

    first = await registry.deploy(MODEL, "1.0", "system", "First deployment.")
    assert first["previous_version"] is None
    second = await registry.deploy(MODEL, "2.0", "ai@example.com", "  ")
    assert (second["previous_version"], second["note"]) == ("1.0", None)
    assert (await registry.deployed(MODEL))["version"] == "2.0"

    # A rollback is one more record: the history is never rewritten.
    await registry.deploy(MODEL, "1.0", "admin@example.com", "False alerts")
    history = await registry.deployments(MODEL)
    assert [(d["previous_version"], d["version"]) for d in history] == [
        ("2.0", "1.0"),
        ("1.0", "2.0"),
        (None, "1.0"),
    ]
    assert history[0]["deployed_by"] == "admin@example.com"
    assert history[0]["deployed_at"] >= history[1]["deployed_at"]
    assert len(await registry.deployments(MODEL, limit=2)) == 2


async def test_deploying_an_unknown_or_current_version_is_refused(registry):
    await register(registry, "1.0")
    with pytest.raises(UnknownModelVersion):
        await registry.deploy(MODEL, "2.0", "ai@example.com")
    await registry.deploy(MODEL, "1.0", "ai@example.com")
    with pytest.raises(AlreadyDeployed):
        await registry.deploy(MODEL, "1.0", "ai@example.com")
    assert len(await registry.deployments(MODEL)) == 1

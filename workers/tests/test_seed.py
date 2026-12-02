"""Seeding the demo fleet."""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from workers.seed import seed_demo_fleet

pytestmark = pytest.mark.anyio


async def test_seed_gives_the_demo_owner_their_vehicle_and_can_be_repeated(
    worker, pg_url
):
    owner_engine = create_async_engine(pg_url("av_owner"))
    superuser = create_async_engine(pg_url("postgres"))
    try:
        await seed_demo_fleet(owner_engine)  # the worker fixture already seeded once
        async with superuser.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT vehicle_id, owner_user_id FROM vehicle"
                    " WHERE tenant_id = 't-acme' ORDER BY vehicle_id"
                )
            )
            assert [tuple(row) for row in rows] == [
                ("veh-07", "owner@example.com"),
                ("veh-09", None),
                ("veh-12", None),
            ]
    finally:
        await owner_engine.dispose()
        await superuser.dispose()

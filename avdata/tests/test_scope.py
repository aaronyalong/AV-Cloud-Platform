"""Vehicle scope: narrowing one request's reads to some of the tenant's vehicles."""

from avdata.mongo import TenantDocuments
from avdata.scope import in_scope, set_vehicle_scope, vehicle_scope

QUERY = {"tenant_id": "t-acme", "status": "ACTIVE"}


def test_without_a_scope_reads_cover_the_whole_tenant():
    assert vehicle_scope() is None
    assert in_scope("veh-09")
    assert TenantDocuments(None, "t-acme")._scoped(QUERY) == QUERY


def test_a_scope_narrows_every_read_to_its_vehicles():
    set_vehicle_scope(frozenset({"veh-07", "veh-21"}))
    try:
        assert in_scope("veh-07") and not in_scope("veh-09")
        docs = TenantDocuments(None, "t-acme")
        assert docs._scoped(QUERY) == {
            **QUERY,
            "vehicle_id": {"$in": ["veh-07", "veh-21"]},
        }
        # A query for one vehicle keeps it only if it is in scope.
        own = docs._scoped({**QUERY, "vehicle_id": "veh-07"})
        other = docs._scoped({**QUERY, "vehicle_id": "veh-09"})
        assert own["vehicle_id"] == {"$in": ["veh-07"]}
        assert other["vehicle_id"] == {"$in": []}
    finally:
        set_vehicle_scope(None)


def test_an_empty_scope_matches_nothing():
    set_vehicle_scope(frozenset())
    try:
        docs = TenantDocuments(None, "t-acme")
        assert docs._scoped(QUERY)["vehicle_id"] == {"$in": []}
    finally:
        set_vehicle_scope(None)

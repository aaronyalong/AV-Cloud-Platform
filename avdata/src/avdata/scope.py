"""Vehicle scope: limits one request to some of its tenant's vehicles.

Tenant isolation stays in Postgres row-level security and TenantDocuments.
This narrows it further for a caller such as a vehicle owner, who may only
see their own vehicles. The API sets the scope once per request; code that
runs outside a request, such as the ingest worker, has no scope.
"""

from contextvars import ContextVar

_scope: ContextVar[frozenset[str] | None] = ContextVar("vehicle_scope", default=None)


def set_vehicle_scope(vehicle_ids: frozenset[str] | None) -> None:
    """Limit the current request to these vehicles. None means the whole tenant."""
    _scope.set(vehicle_ids)


def vehicle_scope() -> frozenset[str] | None:
    return _scope.get()


def in_scope(vehicle_id: str) -> bool:
    scope = _scope.get()
    return scope is None or vehicle_id in scope

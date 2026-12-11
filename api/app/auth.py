"""Sign-in for the local demo: demo users, signed tokens, and role permissions.

A signed-in caller's tenant and role come from their token. Without a token
the tenant still comes from the X-Tenant-Id header, unless AUTH_REQUIRED is
set. Planned: Cognito, verifying its tokens in place of the ones issued here.

The roles and what each may do follow the system dashboard design on the
vla_dashboard_andres branch.
"""

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import text

from avdata.postgres import tenant_transaction
from avdata.scope import in_scope, set_vehicle_scope

TOKEN_TTL_S = 8 * 3600


@dataclass(frozen=True)
class User:
    email: str
    name: str
    role: str
    tenant_id: str


# Stand-ins for Cognito users. Anyone may sign in as any of them: this shows
# what each role can do, it does not keep anyone out.
DEMO_USERS: tuple[User, ...] = (
    User("admin@example.com", "Priya Patel", "platform_admin", "t-acme"),
    User("tadmin@example.com", "Tom Nguyen", "tenant_admin", "t-acme"),
    User("operator@example.com", "Jordan Rivera", "fleet_operator", "t-acme"),
    User("support@example.com", "Mei Chen", "support_staff", "t-acme"),
    User("owner@example.com", "Owen Brooks", "vehicle_owner", "t-acme"),
    User("ai@example.com", "Ana Lopez", "ai_engineer", "t-acme"),
    User("operator2@example.com", "Sam Ortiz", "fleet_operator", "t-beta"),
    # For an external vehicle agent, such as a CARLA bridge. It has no pages.
    User("edge-agent@example.com", "Edge agent", "edge_agent", "t-acme"),
)
USERS_BY_EMAIL = {user.email: user for user in DEMO_USERS}

ROLE_LABELS = {
    "platform_admin": "Platform admin",
    "tenant_admin": "Tenant admin",
    "fleet_operator": "Fleet operator",
    "support_staff": "Support staff",
    "vehicle_owner": "Vehicle owner",
    "ai_engineer": "AI engineer",
    "edge_agent": "Edge agent",
}

_READ = {"fleet:read", "alerts:read", "commands:read"}
PERMISSIONS: dict[str, frozenset[str]] = {
    "platform_admin": frozenset(
        _READ
        | {"stats:read", "stats:export", "health:read", "tenants:switch"}
        | {"models:read", "models:deploy"}
    ),
    "tenant_admin": frozenset(
        _READ
        | {"alerts:act", "alerts:simulate", "commands:send", "devices:write"}
        | {"stats:read", "stats:export", "health:read", "models:read"}
    ),
    "fleet_operator": frozenset(
        _READ
        | {"alerts:act", "alerts:simulate", "commands:send", "devices:write"}
        | {"stats:read", "stats:export", "models:read"}
    ),
    "support_staff": frozenset(_READ | {"alerts:act", "stats:read"}),
    # A deployment serves every tenant, so only these two roles may make one.
    "ai_engineer": frozenset(
        _READ
        | {"alerts:simulate", "stats:read", "stats:export"}
        | {"models:read", "models:deploy"}
    ),
    "vehicle_owner": frozenset(_READ),  # and only for the vehicles they own
    # A vehicle agent sends data and clips, and reads and answers its commands.
    "edge_agent": frozenset({"ingest:write", "commands:read"}),
}

# Page -> the permission needed to open it. The navigation hides the rest.
PAGES: dict[str, str] = {
    "/dashboard": "fleet:read",
    "/": "fleet:read",
    "/alerts": "alerts:read",
    "/devices": "fleet:read",
    "/alert-simulator": "alerts:simulate",
    "/statistics": "stats:read",
    "/system-health": "health:read",
    "/models": "models:read",
}

# (methods, path pattern, permission) for API calls. The first match wins.
RULES: tuple[tuple[frozenset[str], re.Pattern[str], str], ...] = tuple(
    (frozenset(methods.split()), re.compile(pattern), permission)
    for methods, pattern, permission in (
        ("POST", r"^/internal/v1/ingest$", "ingest:write"),
        ("POST", r"^/internal/v1/vehicles/[^/]+/commands/[^/]+/ack$", "ingest:write"),
        ("PUT", r"^/api/v1/media/upload$", "ingest:write"),
        ("GET", r"^/internal/v1/vehicles/[^/]+/commands$", "commands:read"),
        ("POST", r"^/internal/v1/vehicles/", "commands:send"),
        ("POST", r"^/api/v1/alerts", "alerts:simulate"),
        ("PATCH PUT", r"^/api/v1/alerts", "alerts:act"),
        ("GET", r"^/api/v1/(alerts|media)", "alerts:read"),
        ("GET", r"^/api/v1/stats/alerts\.csv$", "stats:export"),
        ("GET", r"^/api/v1/stats", "stats:read"),
        ("GET", r"^/api/v1/system", "health:read"),
        ("GET", r"^/api/v1/models", "models:read"),
        ("POST", r"^/api/v1/models/[^/]+/deployments$", "models:deploy"),
        ("POST PUT", r"^/api/v1/vehicles/", "devices:write"),
        ("GET", r"", "fleet:read"),
    )
)
# A change that no rule names is refused for every role, until a rule is added.
UNLISTED_CHANGE = "unlisted:write"


def required_permission(method: str, path: str) -> str:
    for methods, pattern, permission in RULES:
        if method in methods and pattern.search(path):
            return permission
    return UNLISTED_CHANGE


def profile(user: User) -> dict:
    """What the pages need to know about the signed-in user."""
    permissions = PERMISSIONS[user.role]
    return {
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "role_label": ROLE_LABELS[user.role],
        "tenant_id": user.tenant_id,
        "permissions": sorted(permissions),
        "pages": [page for page, needed in PAGES.items() if needed in permissions],
    }


def _signature(key: bytes, payload: str) -> str:
    return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()


def issue_token(key: bytes, user: User, now: float | None = None) -> str:
    """A token naming the user, signed so it can't be altered, valid for 8 hours."""
    expires = int((time.time() if now is None else now) + TOKEN_TTL_S)
    body = json.dumps({"email": user.email, "exp": expires}).encode()
    payload = base64.urlsafe_b64encode(body).decode()
    return f"{payload}.{_signature(key, payload)}"


def read_token(key: bytes, token: str, now: float | None = None) -> User | None:
    """The token's user, or None if it is altered, expired, or unknown."""
    payload, _, signature = token.partition(".")
    if not hmac.compare_digest(signature, _signature(key, payload)):
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (binascii.Error, ValueError):
        return None
    if claims.get("exp", 0) < (time.time() if now is None else now):
        return None
    return USERS_BY_EMAIL.get(claims.get("email"))


async def current_user(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> User | None:
    """The signed-in user, or None when the request carries no token."""
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    user = (
        read_token(request.app.state.auth_key, token)
        if scheme.lower() == "bearer"
        else None
    )
    if user is None:
        raise HTTPException(401, "sign-in is invalid or has expired")
    return user


async def current_tenant(
    request: Request,
    user: Annotated[User | None, Depends(current_user)],
    x_tenant_id: Annotated[str | None, Header()] = None,
) -> str:
    """The tenant this request acts on.

    A signed-in user acts on their own tenant; only a role with tenants:switch
    may name another one in X-Tenant-Id.
    """
    if user is None:
        if request.app.state.auth_required:
            raise HTTPException(401, "sign-in is required")
        if not x_tenant_id:
            raise HTTPException(401, "X-Tenant-Id header is required")
        return x_tenant_id
    if x_tenant_id and x_tenant_id != user.tenant_id:
        if "tenants:switch" not in PERMISSIONS[user.role]:
            raise HTTPException(403, "your account cannot open another tenant")
        return x_tenant_id
    return user.tenant_id


async def enforce_permissions(
    request: Request, user: Annotated[User | None, Depends(current_user)]
) -> None:
    """Applied to every route: a signed-in user may only do what their role
    allows, and a vehicle owner only for their own vehicles."""
    set_vehicle_scope(None)
    path = request.url.path
    if not path.startswith(("/api/", "/internal/")) or path.startswith("/api/v1/auth/"):
        return
    if user is None:
        if request.app.state.auth_required:
            raise HTTPException(401, "sign-in is required")
        return
    if required_permission(request.method, path) not in PERMISSIONS[user.role]:
        raise HTTPException(
            403, f"{ROLE_LABELS[user.role]} accounts are not allowed to do this"
        )
    if user.role == "vehicle_owner":
        set_vehicle_scope(await owned_vehicles(request, user))
        named = _VEHICLE_IN_PATH.search(path)
        for vehicle_id in (
            named.group(1) if named else None,
            request.query_params.get("vehicle_id"),
        ):
            # The same answer as for a vehicle that doesn't exist.
            if vehicle_id is not None and not in_scope(vehicle_id):
                raise HTTPException(404, "vehicle not found")


_VEHICLE_IN_PATH = re.compile(r"/vehicles/([^/]+)")


async def owned_vehicles(request: Request, user: User) -> frozenset[str]:
    """The vehicles whose owner_user_id is this user. RLS keeps it to their tenant."""
    async with tenant_transaction(request.app.state.engine, user.tenant_id) as conn:
        rows = await conn.execute(
            text("SELECT vehicle_id FROM vehicle WHERE owner_user_id = :owner"),
            {"owner": user.email},
        )
        return frozenset(rows.scalars())

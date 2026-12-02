"""Sign-in: the demo users, signing in as one, and the signed-in user's profile."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from app.auth import (
    DEMO_USERS,
    PERMISSIONS,
    USERS_BY_EMAIL,
    User,
    current_user,
    issue_token,
    profile,
)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class LoginRequest(BaseModel):
    email: str


@router.get("/users")
async def demo_users(request: Request) -> dict:
    """The demo users for the sign-in page, and whether signing in is required."""
    return {
        "required": request.app.state.auth_required,
        "users": [
            {
                "email": user.email,
                "name": user.name,
                "role": user.role,
                "tenant_id": user.tenant_id,
            }
            for user in DEMO_USERS
            # Service accounts have no pages, so the sign-in page leaves them out.
            if PERMISSIONS[user.role] & {"fleet:read", "alerts:read"}
        ],
    }


@router.post("/login")
async def login(request: Request, body: LoginRequest) -> dict:
    """Sign in as a demo user. There is no password: in AWS this is Cognito."""
    user = USERS_BY_EMAIL.get(body.email)
    if user is None:
        raise HTTPException(401, "unknown user")
    return {
        "token": issue_token(request.app.state.auth_key, user),
        "user": profile(user),
    }


@router.get("/me")
async def me(user: Annotated[User | None, Depends(current_user)]) -> dict:
    if user is None:
        raise HTTPException(401, "not signed in")
    return profile(user)

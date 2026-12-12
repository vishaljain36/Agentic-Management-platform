"""Production Authentication & Session Management Routes."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr, Field
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.core.auth_store import DuplicateEmailError, auth_store
from app.core.config import settings
from app.core.security import (
    AuthenticatedUser,
    create_access_token,
    generate_refresh_token,
    get_current_user,
    hash_password,
    hash_refresh_token,
    validate_password_strength,
    verify_password,
)

router = APIRouter()
limiter = Limiter(key_func=get_remote_address)


class RegisterRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=128)


class RefreshRequest(BaseModel):
    refresh_token: Optional[str] = None


def _is_prod() -> bool:
    return settings.NODE_ENV.lower() == "production"


def _set_auth_cookies(
    response: Response, access_token: str, refresh_token: str
) -> None:
    secure = _is_prod()
    response.set_cookie(
        key="access_token",
        value=access_token,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        httponly=True,
        secure=secure,
        samesite="lax",
        path="/",
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
    )


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(key="access_token", path="/")
    response.delete_cookie(key="session_token", path="/")
    response.delete_cookie(key="refresh_token", path="/")


@router.post("/register", status_code=status.HTTP_201_CREATED)
@limiter.limit("10/minute")
async def register(request: Request, payload: RegisterRequest, response: Response):
    validate_password_strength(payload.password)
    pw_hash = hash_password(payload.password)

    try:
        user = auth_store.create_user_with_default_workspace(
            name=payload.name,
            email=payload.email,
            password_hash=pw_hash,
        )
    except DuplicateEmailError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists",
        )

    access_token = create_access_token(
        {
            "sub": user["id"],
            "email": user["email"],
            "role": user["role"],
            "name": user["name"],
        }
    )
    raw_refresh = generate_refresh_token()
    refresh_hash = hash_refresh_token(raw_refresh)
    family_id = str(uuid.uuid4())
    expires_at = datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    auth_store.store_refresh_token(user["id"], refresh_hash, family_id, expires_at)

    _set_auth_cookies(response, access_token, raw_refresh)
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": user["id"],
            "email": user["email"],
            "name": user["name"],
            "role": user["role"],
            "defaultWorkspaceId": user.get("defaultWorkspaceId"),
        },
    }


@router.post("/login")
@limiter.limit("10/minute")
async def login(request: Request, payload: LoginRequest, response: Response):
    user = auth_store.get_user_by_email(payload.email)
    if not user or not verify_password(payload.password, user.get("passwordHash") or ""):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    access_token = create_access_token(
        {
            "sub": user["id"],
            "email": user["email"],
            "role": user["role"],
            "name": user.get("name"),
        }
    )
    raw_refresh = generate_refresh_token()
    refresh_hash = hash_refresh_token(raw_refresh)
    family_id = str(uuid.uuid4())
    expires_at = datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    auth_store.store_refresh_token(user["id"], refresh_hash, family_id, expires_at)

    _set_auth_cookies(response, access_token, raw_refresh)
    return {
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": user["id"],
            "email": user["email"],
            "name": user.get("name"),
            "role": user["role"],
        },
    }


@router.post("/refresh")
async def refresh_session(
    request: Request,
    response: Response,
    payload: Optional[RefreshRequest] = None,
):
    raw_refresh = request.cookies.get("refresh_token") or (
        payload.refresh_token if payload else None
    )
    if not raw_refresh:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing refresh token",
        )

    token_hash = hash_refresh_token(raw_refresh)
    record = auth_store.get_refresh_token(token_hash)
    if not record:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        )

    # Reuse detection: if a previously revoked token is presented, revoke the entire family
    if record.get("revokedAt") is not None:
        auth_store.revoke_token_family(record["familyId"])
        _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token reuse detected; session revoked",
        )

    expires_at = record["expiresAt"]
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= datetime.now(timezone.utc):
        auth_store.revoke_refresh_token(token_hash)
        _clear_auth_cookies(response)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token expired",
        )

    user = auth_store.get_user_by_id(record["userId"])
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )

    new_raw_refresh = generate_refresh_token()
    new_refresh_hash = hash_refresh_token(new_raw_refresh)
    new_expires_at = datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    auth_store.rotate_refresh_token(
        old_token_hash=token_hash,
        new_token_hash=new_refresh_hash,
        user_id=user["id"],
        family_id=record["familyId"],
        expires_at=new_expires_at,
    )

    access_token = create_access_token(
        {
            "sub": user["id"],
            "email": user["email"],
            "role": user["role"],
            "name": user.get("name"),
        }
    )
    _set_auth_cookies(response, access_token, new_raw_refresh)
    return {
        "access_token": access_token,
        "token_type": "bearer",
    }


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    payload: Optional[RefreshRequest] = None,
):
    raw_refresh = request.cookies.get("refresh_token") or (
        payload.refresh_token if payload else None
    )
    if raw_refresh:
        auth_store.revoke_refresh_token(hash_refresh_token(raw_refresh))
    _clear_auth_cookies(response)
    return {"status": "logged_out"}


@router.get("/me")
async def get_me(current_user: AuthenticatedUser = Depends(get_current_user)):
    workspaces = auth_store.get_user_workspaces(current_user.id)
    return {
        "user": {
            "id": current_user.id,
            "email": current_user.email,
            "name": current_user.name,
            "role": current_user.role,
        },
        "workspaces": workspaces,
    }

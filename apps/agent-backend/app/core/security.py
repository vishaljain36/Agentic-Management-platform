import hashlib
import hmac
import secrets
from typing import Optional
from fastapi import Security, HTTPException, status
from fastapi.security import APIKeyHeader

API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)

# Prefix for all generated keys
API_KEY_PREFIX = "void_live_"


def generate_api_key() -> str:
    """Generate a high-entropy cryptographically secure API key."""
    return f"{API_KEY_PREFIX}{secrets.token_hex(24)}"


def hash_api_key(key: str) -> str:
    """Hash an API key using SHA-256 for secure DB persistence."""
    return hashlib.sha256(key.encode()).hexdigest()


def verify_api_key(plain_key: str, hashed_key: str) -> bool:
    """Constant-time verification of an API key against its hash."""
    return hmac.compare_digest(hash_api_key(plain_key), hashed_key)


async def get_api_key(api_key: Optional[str] = Security(API_KEY_HEADER)) -> Optional[str]:
    """Dependency that extracts and validates presence of API key."""
    if not api_key:
        return None
    return api_key


async def require_api_key(api_key: Optional[str] = Security(API_KEY_HEADER)) -> str:
    """Dependency enforcing that a valid API key must be supplied."""
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing required 'X-API-Key' authentication header",
        )
    return api_key


# ---------------------------------------------------------------------------
# JWT & RBAC Authentication (Roles: ADMIN, OPERATOR, VIEWER)
# ---------------------------------------------------------------------------

from datetime import datetime, timedelta, timezone
import re
import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHashError
from fastapi import Depends, Request
from pydantic import BaseModel
from app.core.config import settings

_password_hasher = PasswordHasher()

ROLE_HIERARCHY = {
    "SUPER_ADMIN": 5,
    "OWNER": 4,
    "WORKSPACE_ADMIN": 3,
    "ADMIN": 3,
    "MEMBER": 2,
    "OPERATOR": 2,
    "VIEWER": 1,
}


def validate_password_strength(password: str) -> None:
    """Enforce minimum password strength requirements."""
    if len(password) < 8:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must be at least 8 characters long",
        )
    if not re.search(r"[A-Z]", password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must contain at least one uppercase letter",
        )
    if not re.search(r"[a-z]", password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must contain at least one lowercase letter",
        )
    if not re.search(r"\d", password):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Password must contain at least one digit",
        )


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _password_hasher.hash(password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a plaintext password against an Argon2id hash."""
    if not password_hash:
        return False
    try:
        return _password_hasher.verify(password_hash, plain_password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def generate_refresh_token() -> str:
    """Generate a cryptographically secure opaque refresh token."""
    return secrets.token_urlsafe(48)


def hash_refresh_token(token: str) -> str:
    """Hash a refresh token with SHA-256 for database storage."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_access_token(
    payload: dict,
    expires_delta: Optional[timedelta] = None,
) -> str:
    """Issue a cryptographically signed short-lived JWT access token."""
    to_encode = payload.copy()
    now = datetime.now(timezone.utc)
    expire = now + (expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))
    to_encode.update(
        {
            "exp": expire,
            "iat": now,
            "iss": settings.JWT_ISSUER,
            "aud": settings.JWT_AUDIENCE,
            "type": "access",
        }
    )
    return jwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.ALGORITHM)


def decode_access_token(token: str) -> dict:
    """Decode and verify signature, expiry, issuer, audience, and type of a JWT access token."""
    try:
        decoded = jwt.decode(
            token,
            settings.JWT_SECRET,
            algorithms=[settings.ALGORITHM],
            issuer=settings.JWT_ISSUER,
            audience=settings.JWT_AUDIENCE,
        )
        if decoded.get("type") != "access":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token type",
            )
        return decoded
    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token signature has expired",
        )
    except jwt.InvalidTokenError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid authorization token: {e}",
        )


def verify_rbac_role(user_role: str, minimum_required_role: str) -> bool:
    """Validate if user's role meets or exceeds the required privilege level."""
    user_level = ROLE_HIERARCHY.get(user_role.upper(), 0)
    required_level = ROLE_HIERARCHY.get(minimum_required_role.upper(), 999)
    return user_level >= required_level


class AuthenticatedUser(BaseModel):
    id: str
    email: str
    role: str
    name: Optional[str] = None


def _extract_bearer_or_cookie_token(request: Request) -> Optional[str]:
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token:
            return token
    cookie_token = request.cookies.get("access_token") or request.cookies.get("session_token")
    if cookie_token:
        return cookie_token.strip()
    return None


async def get_current_user(request: Request) -> AuthenticatedUser:
    """FastAPI dependency that verifies JWT and returns the authenticated user."""
    token = _extract_bearer_or_cookie_token(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
        )
    claims = decode_access_token(token)
    user_id = claims.get("sub")
    email = claims.get("email")
    if not user_id or not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token missing required identity claims",
        )
    return AuthenticatedUser(
        id=str(user_id),
        email=str(email),
        role=str(claims.get("role", "MEMBER")),
        name=claims.get("name"),
    )


async def require_authenticated_user(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """Explicit alias enforcing authenticated user."""
    return current_user


def require_workspace_access(minimum_role: str = "VIEWER"):
    """FastAPI dependency factory enforcing workspace membership & minimum RBAC role."""

    async def _dependency(
        workspace_id: str,
        current_user: AuthenticatedUser = Depends(get_current_user),
    ) -> AuthenticatedUser:
        from app.core.auth_store import auth_store

        membership = auth_store.get_workspace_membership(current_user.id, workspace_id)
        if not membership:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: not a member of this workspace",
            )
        member_role = str(membership.get("role", "VIEWER"))
        if not verify_rbac_role(member_role, minimum_role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient workspace permissions (requires {minimum_role})",
            )
        return current_user

    return _dependency


def require_role(minimum_role: str):
    """FastAPI dependency factory enforcing global/platform RBAC role."""

    async def _dependency(
        current_user: AuthenticatedUser = Depends(get_current_user),
    ) -> AuthenticatedUser:
        if not verify_rbac_role(current_user.role, minimum_required_role=minimum_role):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Insufficient permissions (requires {minimum_role})",
            )
        return current_user

    return _dependency


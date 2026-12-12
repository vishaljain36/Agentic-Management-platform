"""Automated tests for Real Authentication, RBAC, and Multi-Tenant Isolation."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import auth as auth_module
from app.core import security
from app.core.auth_store import DuplicateEmailError
from app.core.security import (
    AuthenticatedUser,
    create_access_token,
    get_current_user,
    require_role,
    require_workspace_access,
)


class InMemoryAuthStore:
    def __init__(self) -> None:
        self.users: Dict[str, Dict[str, Any]] = {}
        self.workspaces: Dict[str, Dict[str, Any]] = {}
        self.memberships: List[Dict[str, Any]] = []
        self.refresh_tokens: Dict[str, Dict[str, Any]] = {}

    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        norm = email.lower().strip()
        for u in self.users.values():
            if u["email"] == norm:
                return dict(u)
        return None

    def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        u = self.users.get(user_id)
        return dict(u) if u else None

    def create_user_with_default_workspace(
        self, name: str, email: str, password_hash: str
    ) -> Dict[str, Any]:
        norm = email.lower().strip()
        if self.get_user_by_email(norm):
            raise DuplicateEmailError("Email already registered")
        user_id = str(uuid.uuid4())
        ws_id = str(uuid.uuid4())
        user = {
            "id": user_id,
            "email": norm,
            "name": name.strip(),
            "passwordHash": password_hash,
            "role": "MEMBER",
            "createdAt": datetime.now(timezone.utc),
            "defaultWorkspaceId": ws_id,
        }
        self.users[user_id] = user
        self.workspaces[ws_id] = {
            "id": ws_id,
            "name": f"{name.strip()}'s Workspace",
            "slug": f"ws-{user_id[:8]}",
            "plan": "starter",
            "credits": 100000,
        }
        self.memberships.append(
            {"id": str(uuid.uuid4()), "userId": user_id, "workspaceId": ws_id, "role": "OWNER"}
        )
        return dict(user)

    def get_user_workspaces(self, user_id: str) -> List[Dict[str, Any]]:
        res = []
        for m in self.memberships:
            if m["userId"] == user_id:
                ws = dict(self.workspaces[m["workspaceId"]])
                ws["role"] = m["role"]
                res.append(ws)
        return res

    def get_workspace_membership(
        self, user_id: str, workspace_id: str
    ) -> Optional[Dict[str, Any]]:
        for m in self.memberships:
            if m["userId"] == user_id and m["workspaceId"] == workspace_id:
                return dict(m)
        return None

    def store_refresh_token(
        self, user_id: str, token_hash: str, family_id: str, expires_at: datetime
    ) -> None:
        self.refresh_tokens[token_hash] = {
            "id": str(uuid.uuid4()),
            "userId": user_id,
            "tokenHash": token_hash,
            "familyId": family_id,
            "expiresAt": expires_at,
            "revokedAt": None,
            "replacedByTokenHash": None,
        }

    def get_refresh_token(self, token_hash: str) -> Optional[Dict[str, Any]]:
        rec = self.refresh_tokens.get(token_hash)
        return dict(rec) if rec else None

    def rotate_refresh_token(
        self, old_token_hash: str, new_token_hash: str, user_id: str, family_id: str, expires_at: datetime
    ) -> None:
        self.refresh_tokens[old_token_hash]["revokedAt"] = datetime.now(timezone.utc)
        self.refresh_tokens[old_token_hash]["replacedByTokenHash"] = new_token_hash
        self.store_refresh_token(user_id, new_token_hash, family_id, expires_at)

    def revoke_refresh_token(self, token_hash: str) -> None:
        if token_hash in self.refresh_tokens:
            self.refresh_tokens[token_hash]["revokedAt"] = datetime.now(timezone.utc)

    def revoke_token_family(self, family_id: str) -> None:
        now = datetime.now(timezone.utc)
        for rec in self.refresh_tokens.values():
            if rec["familyId"] == family_id and rec["revokedAt"] is None:
                rec["revokedAt"] = now


@pytest.fixture()
def client(monkeypatch):
    fake_store = InMemoryAuthStore()
    monkeypatch.setattr(auth_module, "auth_store", fake_store)
    import app.core.auth_store as auth_store_mod
    monkeypatch.setattr(auth_store_mod, "auth_store", fake_store)

    app = FastAPI()
    app.include_router(auth_module.router, prefix="/api/v1/auth")

    @app.get("/api/v1/workspaces/{workspace_id}/agents")
    async def list_agents(
        workspace_id: str,
        user: AuthenticatedUser = Depends(require_workspace_access("VIEWER")),
    ):
        return {"workspace_id": workspace_id, "user_id": user.id}

    @app.delete("/api/v1/workspaces/{workspace_id}")
    async def delete_workspace(
        workspace_id: str,
        user: AuthenticatedUser = Depends(require_workspace_access("OWNER")),
    ):
        return {"deleted": workspace_id}

    @app.get("/api/v1/admin/only")
    async def admin_only(
        user: AuthenticatedUser = Depends(require_role("ADMIN")),
    ):
        return {"ok": True}

    return TestClient(app), fake_store


def test_registration_and_duplicate_email(client):
    tc, _ = client
    res = tc.post(
        "/api/v1/auth/register",
        json={"name": "Alice", "email": "alice@example.com", "password": "Password123"},
    )
    assert res.status_code == 201
    data = res.json()
    assert data["access_token"]
    assert data["user"]["email"] == "alice@example.com"
    assert "passwordHash" not in data["user"]

    dup = tc.post(
        "/api/v1/auth/register",
        json={"name": "Alice2", "email": "alice@example.com", "password": "Password123"},
    )
    assert dup.status_code == 409


def test_login_success_and_wrong_password(client):
    tc, _ = client
    tc.post(
        "/api/v1/auth/register",
        json={"name": "Bob", "email": "bob@example.com", "password": "Password123"},
    )
    bad = tc.post(
        "/api/v1/auth/login",
        json={"email": "bob@example.com", "password": "WrongPassword1"},
    )
    assert bad.status_code == 401

    ok = tc.post(
        "/api/v1/auth/login",
        json={"email": "bob@example.com", "password": "Password123"},
    )
    assert ok.status_code == 200
    assert ok.json()["access_token"]


def test_expired_and_invalid_jwt_rejected(client):
    tc, _ = client
    expired = create_access_token(
        {"sub": "u1", "email": "u1@example.com", "role": "MEMBER"},
        expires_delta=timedelta(seconds=-10),
    )
    assert tc.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401
    assert tc.get("/api/v1/auth/me", headers={"Authorization": "Bearer jwt_mock_valid_999"}).status_code == 401
    assert tc.get("/api/v1/auth/me").status_code == 401


def test_refresh_rotation_reuse_detection_and_logout(client):
    tc, _ = client
    tc.post(
        "/api/v1/auth/register",
        json={"name": "Carol", "email": "carol@example.com", "password": "Password123"},
    )
    old_refresh = tc.cookies.get("refresh_token")
    assert old_refresh

    r1 = tc.post("/api/v1/auth/refresh")
    assert r1.status_code == 200
    new_refresh = tc.cookies.get("refresh_token")
    assert new_refresh and new_refresh != old_refresh

    # Reuse of old_refresh must trigger family revocation
    tc.cookies.clear()
    reuse = tc.post("/api/v1/auth/refresh", json={"refresh_token": old_refresh})
    assert reuse.status_code == 401

    # New token in the same family is now also revoked
    after_reuse = tc.post("/api/v1/auth/refresh", json={"refresh_token": new_refresh})
    assert after_reuse.status_code == 401

    # Fresh login + logout revocation
    tc.post("/api/v1/auth/login", json={"email": "carol@example.com", "password": "Password123"})
    fresh_refresh = tc.cookies.get("refresh_token")
    assert tc.post("/api/v1/auth/logout").status_code == 200
    assert tc.post("/api/v1/auth/refresh", json={"refresh_token": fresh_refresh}).status_code == 401


def test_rbac_and_multi_tenant_isolation(client):
    tc, store = client
    res_a = tc.post(
        "/api/v1/auth/register",
        json={"name": "User A", "email": "a@example.com", "password": "Password123"},
    ).json()
    token_a = res_a["access_token"]
    ws_a = res_a["user"]["defaultWorkspaceId"]

    res_b = tc.post(
        "/api/v1/auth/register",
        json={"name": "User B", "email": "b@example.com", "password": "Password123"},
    ).json()
    token_b = res_b["access_token"]
    ws_b = res_b["user"]["defaultWorkspaceId"]

    # User A can access own workspace
    assert (
        tc.get(
            f"/api/v1/workspaces/{ws_a}/agents",
            headers={"Authorization": f"Bearer {token_a}"},
        ).status_code
        == 200
    )

    # User A CANNOT access User B's workspace (multi-tenant isolation)
    assert (
        tc.get(
            f"/api/v1/workspaces/{ws_b}/agents",
            headers={"Authorization": f"Bearer {token_a}"},
        ).status_code
        == 403
    )

    # Global MEMBER cannot access ADMIN-only route
    assert (
        tc.get("/api/v1/admin/only", headers={"Authorization": f"Bearer {token_a}"}).status_code
        == 403
    )

    # Add User B as VIEWER to ws_a -> can read agents, CANNOT delete workspace (requires OWNER)
    store.memberships.append(
        {"id": str(uuid.uuid4()), "userId": res_b["user"]["id"], "workspaceId": ws_a, "role": "VIEWER"}
    )
    assert (
        tc.get(
            f"/api/v1/workspaces/{ws_a}/agents",
            headers={"Authorization": f"Bearer {token_b}"},
        ).status_code
        == 200
    )
    assert (
        tc.delete(
            f"/api/v1/workspaces/{ws_a}",
            headers={"Authorization": f"Bearer {token_b}"},
        ).status_code
        == 403
    )

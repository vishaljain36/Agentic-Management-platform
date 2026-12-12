"""Endpoint-level Authorization & Cross-Tenant Isolation Tests."""

from __future__ import annotations

import uuid
import pytest
from fastapi.testclient import TestClient

from main import app
from app.core.security import create_access_token
from tests.unit.test_auth_rbac_multitenant import InMemoryAuthStore


@pytest.fixture()
def auth_env(monkeypatch):
    store = InMemoryAuthStore()
    import app.core.auth_store as auth_store_mod
    import app.api.v1.agents as agents_mod
    import app.api.v1.workflow as workflow_mod
    import app.api.v1.rag as rag_mod
    import app.api.v1.billing as billing_mod

    for mod in (auth_store_mod, agents_mod, workflow_mod, rag_mod, billing_mod):
        monkeypatch.setattr(mod, "auth_store", store)

    user_a = store.create_user_with_default_workspace("Alice", "alice@t.com", "hash")
    user_b = store.create_user_with_default_workspace("Bob", "bob@t.com", "hash")

    token_a = create_access_token(
        {"sub": user_a["id"], "email": user_a["email"], "role": "MEMBER"}
    )
    token_b = create_access_token(
        {"sub": user_b["id"], "email": user_b["email"], "role": "MEMBER"}
    )
    token_admin = create_access_token(
        {"sub": str(uuid.uuid4()), "email": "admin@t.com", "role": "ADMIN"}
    )

    return {
        "client": TestClient(app),
        "store": store,
        "ws_a": user_a["defaultWorkspaceId"],
        "ws_b": user_b["defaultWorkspaceId"],
        "token_a": token_a,
        "token_b": token_b,
        "token_admin": token_admin,
    }


def test_unauthenticated_requests_rejected(auth_env):
    tc = auth_env["client"]
    ws_a = auth_env["ws_a"]
    assert tc.get("/api/v1/agents").status_code == 401
    assert tc.post("/api/v1/workflow/run", json={"prompt": "hi"}).status_code == 401
    assert tc.post("/api/v1/rag/search", json={"query": "hi", "workspace_id": ws_a}).status_code == 401
    assert tc.get(f"/api/v1/billing/usage/{ws_a}").status_code == 401
    assert tc.get("/api/v1/admin/telemetry/metrics").status_code == 401


def test_cross_tenant_agent_workflow_rag_billing_rejected(auth_env):
    tc = auth_env["client"]
    ws_a, ws_b = auth_env["ws_a"], auth_env["ws_b"]
    h_a = {"Authorization": f"Bearer {auth_env['token_a']}"}
    h_b = {"Authorization": f"Bearer {auth_env['token_b']}"}

    # User A creates an agent in ws_a; User B cannot read it
    created = tc.post(
        "/api/v1/agents",
        json={
            "name": "Secret Agent",
            "system_prompt": "hi",
            "model_provider": "openai",
            "model_name": "gpt-4o",
            "workspace_id": ws_a,
        },
        headers=h_a,
    )
    assert created.status_code == 201
    agent_id = created.json()["id"]
    assert tc.get(f"/api/v1/agents/{agent_id}", headers=h_b).status_code == 403

    # User B cannot run or stream workflow in ws_a
    assert (
        tc.post(
            "/api/v1/workflow/run",
            json={"prompt": "hi", "workspace_id": ws_a},
            headers=h_b,
        ).status_code
        == 403
    )

    # User B cannot search RAG in ws_a
    assert (
        tc.post(
            "/api/v1/rag/search",
            json={"query": "secret", "workspace_id": ws_a},
            headers=h_b,
        ).status_code
        == 403
    )

    # User B cannot view or reset billing in ws_a
    assert tc.get(f"/api/v1/billing/usage/{ws_a}", headers=h_b).status_code == 403
    assert tc.delete(f"/api/v1/billing/usage/{ws_a}", headers=h_b).status_code == 403


def test_owner_is_not_global_admin_for_telemetry(auth_env):
    tc = auth_env["client"]
    h_a = {"Authorization": f"Bearer {auth_env['token_a']}"}
    h_admin = {"Authorization": f"Bearer {auth_env['token_admin']}"}

    # Workspace OWNER (global MEMBER) cannot access global admin telemetry
    assert tc.get("/api/v1/admin/telemetry/metrics", headers=h_a).status_code == 403
    assert tc.post("/api/v1/admin/telemetry/metrics/reset", headers=h_a).status_code == 403

    # Global ADMIN can access telemetry
    assert tc.get("/api/v1/admin/telemetry/metrics", headers=h_admin).status_code == 200

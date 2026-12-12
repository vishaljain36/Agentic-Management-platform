"""PostgreSQL-backed authentication & multi-tenant membership store."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import psycopg2
import psycopg2.extras

from app.core.config import settings


class AuthStoreError(Exception):
    """Base error for auth store operations."""


class DuplicateEmailError(AuthStoreError):
    """Raised when registering an email that already exists."""


class AuthStore:
    """Data access layer for User, Workspace, WorkspaceMember, and RefreshToken."""

    def __init__(self, database_url: Optional[str] = None) -> None:
        self._database_url = database_url or settings.DATABASE_URL

    @contextmanager
    def _conn(self):
        conn = psycopg2.connect(self._database_url)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    'SELECT id, email, name, "passwordHash", role, "createdAt" FROM "User" WHERE email = %s',
                    (email.lower().strip(),),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    'SELECT id, email, name, role, "createdAt" FROM "User" WHERE id = %s',
                    (user_id,),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def create_user_with_default_workspace(
        self, name: str, email: str, password_hash: str
    ) -> Dict[str, Any]:
        normalized_email = email.lower().strip()
        user_id = str(uuid.uuid4())
        workspace_id = str(uuid.uuid4())
        member_id = str(uuid.uuid4())
        slug = f"ws-{user_id[:8]}"
        now = datetime.now(timezone.utc)

        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute('SELECT id FROM "User" WHERE email = %s', (normalized_email,))
                if cur.fetchone():
                    raise DuplicateEmailError("Email already registered")

                cur.execute(
                    'INSERT INTO "User" (id, email, name, "passwordHash", role, "createdAt", "updatedAt") '
                    "VALUES (%s, %s, %s, %s, 'MEMBER', %s, %s) "
                    'RETURNING id, email, name, role, "createdAt"',
                    (user_id, normalized_email, name.strip(), password_hash, now, now),
                )
                user = dict(cur.fetchone())

                cur.execute(
                    'INSERT INTO "Workspace" (id, name, slug, plan, credits, "createdAt", "updatedAt") '
                    "VALUES (%s, %s, %s, 'starter', 100000, %s, %s)",
                    (workspace_id, f"{name.strip()}'s Workspace", slug, now, now),
                )

                cur.execute(
                    'INSERT INTO "WorkspaceMember" (id, role, "userId", "workspaceId") '
                    "VALUES (%s, 'OWNER', %s, %s)",
                    (member_id, user_id, workspace_id),
                )

                user["defaultWorkspaceId"] = workspace_id
                return user

    def get_user_workspaces(self, user_id: str) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    'SELECT w.id, w.name, w.slug, w.plan, w.credits, wm.role '
                    'FROM "WorkspaceMember" wm '
                    'JOIN "Workspace" w ON w.id = wm."workspaceId" '
                    'WHERE wm."userId" = %s',
                    (user_id,),
                )
                return [dict(r) for r in cur.fetchall()]

    def get_workspace_membership(
        self, user_id: str, workspace_id: str
    ) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    'SELECT id, role, "userId", "workspaceId" '
                    'FROM "WorkspaceMember" '
                    'WHERE "userId" = %s AND "workspaceId" = %s',
                    (user_id, workspace_id),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def store_refresh_token(
        self, user_id: str, token_hash: str, family_id: str, expires_at: datetime
    ) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'INSERT INTO "RefreshToken" (id, "userId", "tokenHash", "familyId", "expiresAt", "createdAt") '
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (str(uuid.uuid4()), user_id, token_hash, family_id, expires_at, datetime.now(timezone.utc)),
                )

    def get_refresh_token(self, token_hash: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    'SELECT id, "userId", "tokenHash", "familyId", "expiresAt", "revokedAt", "replacedByTokenHash" '
                    'FROM "RefreshToken" WHERE "tokenHash" = %s',
                    (token_hash,),
                )
                row = cur.fetchone()
                return dict(row) if row else None

    def rotate_refresh_token(
        self, old_token_hash: str, new_token_hash: str, user_id: str, family_id: str, expires_at: datetime
    ) -> None:
        now = datetime.now(timezone.utc)
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'UPDATE "RefreshToken" SET "revokedAt" = %s, "replacedByTokenHash" = %s '
                    'WHERE "tokenHash" = %s',
                    (now, new_token_hash, old_token_hash),
                )
                cur.execute(
                    'INSERT INTO "RefreshToken" (id, "userId", "tokenHash", "familyId", "expiresAt", "createdAt") '
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (str(uuid.uuid4()), user_id, new_token_hash, family_id, expires_at, now),
                )

    def revoke_refresh_token(self, token_hash: str) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'UPDATE "RefreshToken" SET "revokedAt" = %s WHERE "tokenHash" = %s AND "revokedAt" IS NULL',
                    (datetime.now(timezone.utc), token_hash),
                )

    def revoke_token_family(self, family_id: str) -> None:
        with self._conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    'UPDATE "RefreshToken" SET "revokedAt" = %s WHERE "familyId" = %s AND "revokedAt" IS NULL',
                    (datetime.now(timezone.utc), family_id),
                )


auth_store = AuthStore()

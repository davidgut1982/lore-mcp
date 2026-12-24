"""Live PostgreSQL test for migration 012 (Issue #46).

Applies ``migrations/012_hard_negative_pairs_grants.sql`` against the
integration database and checks that the app role ends up with SELECT, INSERT,
UPDATE and DELETE on ``knowledge.hard_negative_pairs``, that a second run is a
no-op, that a missing role raises (so psql ON_ERROR_STOP fails loudly), and that
the ``lore.app_role`` setting overrides the default role.

Requires a reachable PostgreSQL (DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD)
whose user may CREATE ROLE (true for the CI service container, where DB_USER is
the bootstrap superuser). Skipped otherwise. Roles are created only if missing,
and in that case they are revoked and dropped again afterwards.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.slow, pytest.mark.integration]

psycopg2 = pytest.importorskip("psycopg2")

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
APP_ROLE = "latvian_user"
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE")


@pytest.fixture
def conn() -> Iterator[Any]:
    if os.getenv("DB_BACKEND", "").strip().lower() not in {"local", "postgres", "postgresql"}:
        pytest.skip("DB_BACKEND is not PostgreSQL")
    try:
        c = psycopg2.connect(
            host=os.getenv("DB_HOST", "localhost"),
            port=int(os.getenv("DB_PORT", "5432")),
            dbname=os.getenv("DB_NAME", "lore"),
            user=os.getenv("DB_USER", "lore_user"),
            password=os.getenv("DB_PASSWORD", ""),
            connect_timeout=3,
        )
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user")
        if not cur.fetchone()[0]:
            c.close()
            pytest.skip("DB_USER cannot CREATE ROLE")
        cur.execute("SELECT to_regclass('knowledge.kb_entries')")
        if cur.fetchone()[0] is None:
            c.close()
            pytest.skip("knowledge.kb_entries missing (schema not bootstrapped)")
    yield c
    c.close()


def _apply(cur: Any, name: str) -> None:
    cur.execute((MIGRATIONS / name).read_text())


def _granted(cur: Any, role: str = APP_ROLE) -> dict[str, bool]:
    return {p: _has(cur, role, p) for p in PRIVILEGES}


def _has(cur: Any, role: str, privilege: str) -> bool:
    cur.execute(
        "SELECT has_table_privilege(%s, 'knowledge.hard_negative_pairs', %s)",
        (role, privilege),
    )
    return bool(cur.fetchone()[0])


def _role_exists(cur: Any, role: str = APP_ROLE) -> bool:
    cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
    return cur.fetchone() is not None


def _drop_role(cur: Any, role: str) -> None:
    cur.execute(f"REVOKE ALL ON knowledge.hard_negative_pairs FROM {role}")
    cur.execute(f"DROP ROLE {role}")


def test_migration_012_grants_app_role_idempotently(conn: Any) -> None:
    with conn.cursor() as cur:
        _apply(cur, "007_hard_negative_pairs.sql")  # idempotent CREATE IF NOT EXISTS
        created_role = not _role_exists(cur)
        if created_role:
            cur.execute(f"CREATE ROLE {APP_ROLE} NOLOGIN")
        try:
            _apply(cur, "012_hard_negative_pairs_grants.sql")
            assert _granted(cur) == dict.fromkeys(PRIVILEGES, True)
            # Second run must succeed and leave the same state.
            _apply(cur, "012_hard_negative_pairs_grants.sql")
            assert _granted(cur) == dict.fromkeys(PRIVILEGES, True)
        finally:
            if created_role:
                _drop_role(cur, APP_ROLE)


def test_migration_012_raises_when_role_missing(conn: Any) -> None:
    missing = "lore_test_no_such_role"
    with conn.cursor() as cur:
        _apply(cur, "007_hard_negative_pairs.sql")
        assert not _role_exists(cur, missing)
        cur.execute("SET lore.app_role = %s", (missing,))
        try:
            with pytest.raises(psycopg2.Error, match="does not exist"):
                _apply(cur, "012_hard_negative_pairs_grants.sql")
        finally:
            cur.execute("RESET lore.app_role")


def test_migration_012_role_override(conn: Any) -> None:
    role = "lore_test_app_role"
    with conn.cursor() as cur:
        _apply(cur, "007_hard_negative_pairs.sql")
        created = not _role_exists(cur, role)
        if created:
            cur.execute(f"CREATE ROLE {role} NOLOGIN")
        cur.execute("SET lore.app_role = %s", (role,))
        try:
            _apply(cur, "012_hard_negative_pairs_grants.sql")
            assert _granted(cur, role) == dict.fromkeys(PRIVILEGES, True)
        finally:
            cur.execute("RESET lore.app_role")
            if created:
                _drop_role(cur, role)

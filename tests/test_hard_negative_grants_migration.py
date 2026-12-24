"""Static checks for migration 012 (Issue #46: hard_negative_pairs grants).

Migration 007 created ``knowledge.hard_negative_pairs`` with no GRANT, so the
production app role (``latvian_user``) got "permission denied" from
get_hard_negatives. Migration 012 grants the CRUD privileges plus USAGE/SELECT
on any owned sequence.

These tests need no database. The live behaviour (grant actually applied,
idempotent re-run, missing role raises, lore.app_role override) is exercised by
``tests/integration/test_hard_negative_grants_postgres.py``.
"""

from __future__ import annotations

from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
MIGRATION_PATH = MIGRATIONS_DIR / "012_hard_negative_pairs_grants.sql"


def _sql_body() -> str:
    """Migration text with full-line comments removed, whitespace collapsed."""
    lines = [
        line
        for line in MIGRATION_PATH.read_text().splitlines()
        if not line.lstrip().startswith("--")
    ]
    return " ".join(" ".join(lines).split())


def test_migration_012_exists_and_number_is_unique() -> None:
    assert MIGRATION_PATH.is_file()
    numbered = [p.name for p in MIGRATIONS_DIR.glob("012_*.sql")]
    assert numbered == [MIGRATION_PATH.name]


def test_grants_crud_on_hard_negative_pairs() -> None:
    body = _sql_body()
    assert (
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE knowledge.hard_negative_pairs TO %I" in body
    )


def test_grants_usage_select_on_owned_sequences() -> None:
    body = _sql_body()
    assert "GRANT USAGE, SELECT ON SEQUENCE %s TO %I" in body
    # Serial ('a') and identity ('i') ownership dependencies are both covered.
    assert "deptype IN ('a', 'i')" in body


def test_app_role_defaults_to_latvian_user_with_override() -> None:
    body = _sql_body()
    # lore.app_role overrides; unset (NULL) or empty falls back to latvian_user.
    assert "coalesce( nullif(current_setting('lore.app_role', true), ''), 'latvian_user' )" in body


def test_header_documents_role_and_apply_command() -> None:
    header = MIGRATION_PATH.read_text().split("DO $$", 1)[0]
    assert "APP ROLE" in header
    assert "latvian_user" in header
    assert "user=postgres" in header
    assert "-v ON_ERROR_STOP=1 -f migrations/012_hard_negative_pairs_grants.sql" in header
    assert "PGOPTIONS='-c lore.app_role=<role>' psql" in header
    # sudo's env_reset drops PGOPTIONS, so the sudo form must pass it via env.
    assert (
        "sudo -u postgres env PGOPTIONS='-c lore.app_role=<role>' psql -d <lore db> "
        "-v ON_ERROR_STOP=1 -f migrations/012_hard_negative_pairs_grants.sql" in header
    )
    for line in header.splitlines():
        if "sudo -u postgres" in line and "PGOPTIONS" in line:
            assert "sudo -u postgres env PGOPTIONS=" in line, line


def _block(body: str, start: str) -> str:
    """The IF ... END IF; block beginning with *start*."""
    i = body.index(start)
    return body[i : body.index("END IF;", i)]


def test_missing_role_raises_exception() -> None:
    """A missing role must fail loudly (psql ON_ERROR_STOP exits non-zero)
    instead of silently leaving the database unfixed."""
    block = _block(_sql_body(), "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = app_role)")
    assert "RAISE EXCEPTION" in block
    assert "RETURN" not in block


def test_missing_table_skips_with_notice() -> None:
    body = _sql_body()
    block = _block(body, "IF to_regclass('knowledge.hard_negative_pairs') IS NULL")
    assert "RAISE NOTICE" in block
    assert "RETURN;" in block
    # The table check runs first: with no table there is nothing to fix.
    assert body.index("to_regclass(") < body.index("FROM pg_roles")


def test_migration_is_non_destructive() -> None:
    upper = _sql_body().upper()
    for forbidden in ("REVOKE", "DROP ", "ALTER TABLE", "TRUNCATE", "CONCURRENTLY"):
        assert forbidden not in upper, forbidden

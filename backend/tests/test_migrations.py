"""Regression test for the real Alembic migration chain.

Runs the actual upgrade scripts (not Base.metadata.create_all) against a
disposable PostgreSQL database on the same server as the test database, to
exercise the taxonomy migrations' PostgreSQL enum ADD VALUE / RENAME VALUE
statements and legacy-value remapping SQL, which a metadata-only schema never
touches.

Never operates on the development database or `correspond_test`: every
database name this file creates or drops is generated here, and is checked
against _assert_safe_migration_target before any CREATE/DROP/terminate call.
"""

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from tests.conftest import TEST_DATABASE_URL

_BASE_URL = make_url(TEST_DATABASE_URL)
_ADMIN_URL = _BASE_URL.set(database="postgres")
# The two databases this file must never create, drop, or send
# pg_terminate_backend against.
_FORBIDDEN_DB_NAMES = {_BASE_URL.database, "postgres", "correspond"}
_MIGRATION_DB_PREFIX = "correspond_migration_test_"

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_ALEMBIC_INI = _BACKEND_DIR / "alembic.ini"
_ALEMBIC_DIR = _BACKEND_DIR / "alembic"

# Revisions from the migration chain (see alembic/versions/).
_PRE_TAXONOMY_REVISION = "e4d60e518b94"
_FIRST_TAXONOMY_REVISION = "b7a1c3d9e2f4"
_SECOND_TAXONOMY_REVISION = "c9d4e1f7a2b8"


def _assert_safe_migration_target(db_name: str, url) -> None:
    """Refuse to touch anything but a database this file itself generated."""
    assert db_name.startswith(_MIGRATION_DB_PREFIX), f"refusing to operate on unexpected database {db_name!r}"
    assert db_name not in _FORBIDDEN_DB_NAMES, f"refusing to operate on protected database {db_name!r}"
    assert make_url(url).database == db_name, "URL/db_name mismatch -- refusing to proceed"


@pytest.fixture
def migration_db():
    """A uniquely named, disposable database on the test Postgres server.

    Created fresh for this test run and dropped in a finally block, so
    cleanup also runs when the test body raises (e.g. a failed assertion).
    """
    db_name = f"{_MIGRATION_DB_PREFIX}{uuid.uuid4().hex}"
    migration_url = _BASE_URL.set(database=db_name)
    _assert_safe_migration_target(db_name, migration_url)

    admin_engine = create_engine(_ADMIN_URL, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    finally:
        admin_engine.dispose()

    try:
        yield db_name, migration_url
    finally:
        _assert_safe_migration_target(db_name, migration_url)
        admin_engine = create_engine(_ADMIN_URL, isolation_level="AUTOCOMMIT")
        try:
            with admin_engine.connect() as conn:
                # Defense in depth: the test is expected to have closed its
                # own connections already, but terminate anything left on
                # this specific, already-validated database (never FORCE,
                # never any other database) before dropping it.
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :name AND pid <> pg_backend_pid()"
                    ),
                    {"name": db_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}"'))
        finally:
            admin_engine.dispose()


def _upgrade(db_name: str, migration_url, revision: str) -> None:
    """Run the real Alembic upgrade against the temp database only.

    alembic/env.py does `config.set_main_option("sqlalchemy.url",
    get_settings().database_url)`, which overrides anything set on the
    Config object -- so the only reliable way to redirect it is to make
    get_settings() itself return the temp URL for the duration of this one
    call. Patching the function on app.core.config (rather than mutating
    DATABASE_URL + the get_settings lru_cache) means every other already
    -imported module that captured a Settings object at its own import time
    is untouched, and the patch is reverted the moment this call returns --
    nothing leaks into any other test.
    """
    _assert_safe_migration_target(db_name, migration_url)

    cfg = Config(str(_ALEMBIC_INI))
    cfg.set_main_option("script_location", str(_ALEMBIC_DIR))

    # str(url) masks the password with "***" by default (SQLAlchemy's safe
    # __str__); the real password is required here since this string is what
    # env.py actually connects with.
    fake_settings = SimpleNamespace(database_url=migration_url.render_as_string(hide_password=False))
    with patch("app.core.config.get_settings", return_value=fake_settings):
        command.upgrade(cfg, revision)


def _seed(conn, user_id, email_rows, analysis_rows, task_rows=(), create_user=True):
    if create_user:
        conn.execute(
            text("INSERT INTO users (id, email, password_hash) VALUES (:id, :email, NULL)"),
            {"id": user_id, "email": "migration-test@correspond.app"},
        )
    for row in email_rows:
        conn.execute(
            text(
                "INSERT INTO emails (id, user_id, sender, recipient, subject, body_text, "
                "received_at, is_read, source) "
                "VALUES (:id, :user_id, 'sender@example.com', 'recipient@example.com', "
                ":subject, '', now(), false, 'SAMPLE')"
            ),
            {"id": row["id"], "user_id": user_id, "subject": row["subject"]},
        )
    for row in analysis_rows:
        # category_overridden/priority_overridden are NOT NULL with no
        # server_default (9e02c5f4b348 backfills existing rows, then drops
        # the default), so every insert must supply them explicitly.
        base_fields = {"category_overridden": False, "priority_overridden": False}
        fields = {**base_fields, **row["fields"]}
        columns = ["id", "email_id", "summary"] + list(fields.keys())
        placeholders = ", ".join(f":{c}" for c in columns)
        conn.execute(
            text(f"INSERT INTO email_analyses ({', '.join(columns)}) VALUES ({placeholders})"),
            {"id": row["id"], "email_id": row["email_id"], "summary": "", **fields},
        )
    for row in task_rows:
        conn.execute(
            text(
                "INSERT INTO tasks (id, user_id, source_email_id, title, priority, status, "
                "is_user_confirmed) "
                "VALUES (:id, :user_id, :source_email_id, 'migration test task', :priority, "
                "'SUGGESTED', false)"
            ),
            {"id": row["id"], "user_id": user_id, "source_email_id": row["source_email_id"], "priority": row["priority"]},
        )


def _row(conn, table, row_id, columns):
    result = conn.execute(
        text(f"SELECT {', '.join(columns)} FROM {table} WHERE id = :id"), {"id": row_id}
    ).one()
    return dict(zip(columns, result))


def test_taxonomy_migrations_remap_legacy_values_and_preserve_schema(migration_db):
    db_name, migration_url = migration_db

    # ---- Stage A: upgrade to the schema immediately before the taxonomy work ----
    _upgrade(db_name, migration_url, _PRE_TAXONOMY_REVISION)

    engine = create_engine(migration_url)
    try:
        user_id = str(uuid.uuid4())
        ids = {name: str(uuid.uuid4()) for name in [
            "ai_important", "user_important", "ai_suspicious", "user_suspicious", "control",
        ]}

        with engine.begin() as conn:
            _seed(
                conn,
                user_id,
                email_rows=[{"id": ids[n], "subject": n} for n in ids],
                analysis_rows=[
                    {"id": str(uuid.uuid4()), "email_id": ids["ai_important"],
                     "fields": {"ai_category": "IMPORTANT", "ai_priority": "MEDIUM"}},
                    {"id": str(uuid.uuid4()), "email_id": ids["user_important"],
                     "fields": {"user_category": "IMPORTANT"}},
                    {"id": str(uuid.uuid4()), "email_id": ids["ai_suspicious"],
                     "fields": {"ai_category": "POTENTIALLY_SUSPICIOUS"}},
                    {"id": str(uuid.uuid4()), "email_id": ids["user_suspicious"],
                     "fields": {"user_category": "POTENTIALLY_SUSPICIOUS"}},
                    {"id": str(uuid.uuid4()), "email_id": ids["control"],
                     "fields": {"ai_category": "REQUIRES_ACTION", "ai_priority": "HIGH"}},
                ],
            )

        # ---- Stage B: first taxonomy migration ----
        _upgrade(db_name, migration_url, _FIRST_TAXONOMY_REVISION)

        with engine.connect() as conn:
            cols = ["ai_category", "user_category", "ai_security_risk"]
            ai_important = _row(conn, "email_analyses", _email_analysis_id(conn, ids["ai_important"]), cols)
            user_important = _row(conn, "email_analyses", _email_analysis_id(conn, ids["user_important"]), cols)
            ai_suspicious = _row(conn, "email_analyses", _email_analysis_id(conn, ids["ai_suspicious"]), cols)
            user_suspicious = _row(conn, "email_analyses", _email_analysis_id(conn, ids["user_suspicious"]), cols)
            control = _row(conn, "email_analyses", _email_analysis_id(conn, ids["control"]),
                            ["ai_category", "ai_priority", "ai_security_risk"])

        assert ai_important["ai_category"] is None
        assert user_important["user_category"] == "REQUIRES_ACTION"
        assert ai_suspicious["ai_category"] is None
        assert ai_suspicious["ai_security_risk"] == "SUSPICIOUS"
        assert user_suspicious["user_category"] == "INFORMATIONAL"
        assert user_suspicious["ai_security_risk"] == "SUSPICIOUS"
        assert control["ai_category"] == "REQUIRES_ACTION"
        assert control["ai_priority"] == "HIGH"
        assert control["ai_security_risk"] == "NONE"

        # Seed values that only became valid once the first taxonomy
        # migration ran (WAITING_ON, CRITICAL, SUSPICIOUS, DANGEROUS all
        # come from b7a1c3d9e2f4 itself), covering both the ai_ and user_
        # override columns, plus tasks.priority.
        stage_b_ids = {name: str(uuid.uuid4()) for name in [
            "informational_ai", "informational_user", "promotional_ai", "promotional_user",
            "waiting_ai", "waiting_user", "critical_ai_priority", "critical_user_priority",
            "suspicious_risk", "dangerous_risk", "critical_task_source",
        ]}
        task_id = str(uuid.uuid4())

        with engine.begin() as conn:
            _seed(
                conn,
                user_id,
                email_rows=[{"id": v, "subject": k} for k, v in stage_b_ids.items()],
                analysis_rows=[
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["informational_ai"],
                     "fields": {"ai_category": "INFORMATIONAL"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["informational_user"],
                     "fields": {"user_category": "INFORMATIONAL"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["promotional_ai"],
                     "fields": {"ai_category": "PROMOTIONAL"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["promotional_user"],
                     "fields": {"user_category": "PROMOTIONAL"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["waiting_ai"],
                     "fields": {"ai_category": "WAITING_ON"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["waiting_user"],
                     "fields": {"user_category": "WAITING_ON"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["critical_ai_priority"],
                     "fields": {"ai_priority": "CRITICAL"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["critical_user_priority"],
                     "fields": {"user_priority": "CRITICAL"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["suspicious_risk"],
                     "fields": {"ai_security_risk": "SUSPICIOUS"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["dangerous_risk"],
                     "fields": {"ai_security_risk": "DANGEROUS"}},
                    {"id": str(uuid.uuid4()), "email_id": stage_b_ids["critical_task_source"],
                     "fields": {}},
                ],
                task_rows=[
                    {"id": task_id, "source_email_id": stage_b_ids["critical_task_source"], "priority": "CRITICAL"},
                ],
                create_user=False,
            )

        # ---- Stage C: second taxonomy migration (head) ----
        _upgrade(db_name, migration_url, _SECOND_TAXONOMY_REVISION)

        with engine.connect() as conn:
            cat_cols = ["ai_category", "user_category"]
            informational = (
                _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["informational_ai"]), cat_cols),
                _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["informational_user"]), cat_cols),
            )
            promotional = (
                _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["promotional_ai"]), cat_cols),
                _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["promotional_user"]), cat_cols),
            )
            waiting = (
                _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["waiting_ai"]), cat_cols),
                _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["waiting_user"]), cat_cols),
            )
            prio_cols = ["ai_priority", "user_priority"]
            critical_ai = _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["critical_ai_priority"]), prio_cols)
            critical_user = _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["critical_user_priority"]), prio_cols)
            suspicious = _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["suspicious_risk"]), ["ai_security_risk"])
            dangerous = _row(conn, "email_analyses", _email_analysis_id(conn, stage_b_ids["dangerous_risk"]), ["ai_security_risk"])
            task_row = _row(conn, "tasks", task_id, ["priority"])
            control_after = _row(conn, "email_analyses", _email_analysis_id(conn, ids["control"]), ["ai_category", "ai_priority"])
            # Stage A's user_suspicious row became user_category='INFORMATIONAL' in
            # stage B; stage C's blanket INFORMATIONAL->UPDATES remap sweeps it up
            # too, the same as a row that was natively INFORMATIONAL from the start.
            user_suspicious_after = _row(conn, "email_analyses", _email_analysis_id(conn, ids["user_suspicious"]), ["user_category", "ai_security_risk"])

        assert informational[0]["ai_category"] == "UPDATES"
        assert informational[1]["user_category"] == "UPDATES"
        assert promotional[0]["ai_category"] == "REVIEW_LATER"
        assert promotional[1]["user_category"] == "REVIEW_LATER"
        assert waiting[0]["ai_category"] == "PRIMARY"
        assert waiting[1]["user_category"] == "PRIMARY"
        assert critical_ai["ai_priority"] == "HIGH"
        assert critical_user["user_priority"] == "HIGH"
        assert task_row["priority"] == "HIGH"
        assert suspicious["ai_security_risk"] == "LOW"
        assert dangerous["ai_security_risk"] == "HIGH"
        assert control_after["ai_category"] == "REQUIRES_ACTION"
        assert control_after["ai_priority"] == "HIGH"
        assert user_suspicious_after["user_category"] == "UPDATES"
        assert user_suspicious_after["ai_security_risk"] == "LOW"

        _assert_schema_matches_models(engine)
    finally:
        engine.dispose()


def _email_analysis_id(conn, email_id):
    return conn.execute(
        text("SELECT id FROM email_analyses WHERE email_id = :email_id"), {"email_id": email_id}
    ).scalar_one()


def _assert_schema_matches_models(engine) -> None:
    """Reflect the migrated database and compare it to the current models.

    Uses SQLAlchemy inspection / pg_catalog only -- never
    Base.metadata.create_all(), which would silently paper over a migration
    that failed to add something the models expect.
    """
    from app.core.database import Base

    inspector = inspect(engine)
    live_tables = set(inspector.get_table_names())
    expected_tables = set(Base.metadata.tables.keys())
    assert expected_tables <= live_tables, f"missing tables: {expected_tables - live_tables}"

    for table_name, table in Base.metadata.tables.items():
        live_columns = {c["name"] for c in inspector.get_columns(table_name)}
        expected_columns = set(table.columns.keys())
        assert expected_columns <= live_columns, f"{table_name} missing columns: {expected_columns - live_columns}"

    with engine.connect() as conn:
        def enum_labels(type_name):
            rows = conn.execute(
                text(
                    "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                    "WHERE t.typname = :name ORDER BY e.enumsortorder"
                ),
                {"name": type_name},
            ).scalars().all()
            return set(rows)

        email_category_labels = enum_labels("email_category")
        priority_level_labels = enum_labels("priority_level")
        security_risk_labels = enum_labels("security_risk")

    # Labels the current application writes must exist.
    assert {"PRIMARY", "REQUIRES_ACTION", "UPDATES", "REVIEW_LATER", "SECURITY_QUARANTINE"} <= email_category_labels
    assert {"LOW", "MEDIUM", "HIGH"} <= priority_level_labels
    assert {"NONE", "LOW", "HIGH"} <= security_risk_labels
    # Legacy labels added by ADD VALUE survive (Postgres cannot drop enum labels).
    assert {"IMPORTANT", "INFORMATIONAL", "PROMOTIONAL", "POTENTIALLY_SUSPICIOUS", "WAITING_ON"} <= email_category_labels
    assert "CRITICAL" in priority_level_labels
    # SUSPICIOUS/DANGEROUS were renamed, not added to -- the old names are gone.
    assert "SUSPICIOUS" not in security_risk_labels
    assert "DANGEROUS" not in security_risk_labels

    unique_constraints = {uc["name"] for uc in inspector.get_unique_constraints("emails")}
    assert "uq_account_provider_message" in unique_constraints
    email_analyses_indexes = inspector.get_indexes("email_analyses")
    assert any(ix["unique"] and ix["column_names"] == ["email_id"] for ix in email_analyses_indexes)

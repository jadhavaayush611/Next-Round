from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text


def test_alembic_migrations_upgrade_and_downgrade(tmp_path: Path) -> None:
    """Verifies that Alembic migrations up to 013_create_evaluation_engine_tables upgrade and downgrade cleanly."""
    backend_dir = Path(__file__).resolve().parent.parent
    ini_path = backend_dir / "alembic.ini"
    alembic_cfg = Config(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))

    test_db = tmp_path / "migration_test.db"
    sqlite_url = f"sqlite:///{test_db.as_posix()}"

    # Setup base database schema with initial users table prior to migration 001
    engine = create_engine(sqlite_url)
    with engine.connect() as conn:
        conn.execute(
            text("""
                CREATE TABLE users (
                    id CHAR(32) PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    hashed_password VARCHAR(255) NOT NULL,
                    name VARCHAR(255) NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                );
                """)
        )
        conn.commit()

    with patch("app.config.settings.Settings.sqlalchemy_database_url", sqlite_url):
        # 1. Upgrade to latest migration (head) -> runs 001 through 015
        command.upgrade(alembic_cfg, "head")

        # 2. Downgrade 015 -> 014 -> 015 and 014 -> 013 -> head
        command.downgrade(alembic_cfg, "014_add_evidence_item_source_locator_unique")
        command.upgrade(alembic_cfg, "head")
        command.downgrade(alembic_cfg, "013_create_evaluation_engine_tables")
        command.upgrade(alembic_cfg, "head")

        # 3. Downgrade 013 to 012
        command.downgrade(
            alembic_cfg, "012_create_assessment_attempts_and_submissions_tables"
        )

        # 3. Upgrade back to head to verify re-application of 013
        command.upgrade(alembic_cfg, "head")

        # 4. Downgrade 013 and 012 to 011
        command.downgrade(alembic_cfg, "011_create_competencies_and_assessments_tables")

        # 3. Upgrade back to head to verify re-application of 012
        command.upgrade(alembic_cfg, "head")

        # 4. Downgrade 012 and 011 to 010
        command.downgrade(alembic_cfg, "010_create_role_requirements_table")

        # 5. Upgrade back to head to verify re-application of 011 and 012
        command.upgrade(alembic_cfg, "head")

        # 4. Downgrade 011 and 010 to 009
        command.downgrade(alembic_cfg, "009_create_candidate_skills_tables")

        # 5. Upgrade back to head to verify re-application of 010 and 011
        command.upgrade(alembic_cfg, "head")

        # 6. Downgrade to 008
        command.downgrade(alembic_cfg, "008_create_skills_table")

        # 7. Upgrade back to head
        command.upgrade(alembic_cfg, "head")

        # 8. Downgrade to 007
        command.downgrade(alembic_cfg, "007_create_verification_results_table")

        # 9. Upgrade back to head
        command.upgrade(alembic_cfg, "head")

        # 10. Downgrade to 006
        command.downgrade(alembic_cfg, "006_create_evidence_items_table")

        # 11. Upgrade back to head
        command.upgrade(alembic_cfg, "head")

        # 12. Downgrade to 005
        command.downgrade(alembic_cfg, "005_create_evidence_sources_table")

        # 13. Upgrade back to head
        command.upgrade(alembic_cfg, "head")

        # 14. Downgrade to 004
        command.downgrade(alembic_cfg, "004_create_candidate_profile_target_and_claims")

        # 15. Upgrade back to head
        command.upgrade(alembic_cfg, "head")

        # 16. Downgrade down to 003
        command.downgrade(alembic_cfg, "003_create_resume_parses_table")

        # 17. Upgrade back to head
        command.upgrade(alembic_cfg, "head")

        # 18. Downgrade down to 002
        command.downgrade(alembic_cfg, "002_create_resumes_table")

        # 19. Upgrade back to head to verify idempotent full chain upgrade
        command.upgrade(alembic_cfg, "head")


def test_migration_014_preflight_detects_duplicate_source_locators(
    tmp_path: Path,
) -> None:
    """Verifies migration 014 fails with an actionable RuntimeError without mutating duplicate rows."""
    backend_dir = Path(__file__).resolve().parent.parent
    ini_path = backend_dir / "alembic.ini"
    alembic_cfg = Config(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))

    test_db = tmp_path / "migration_dup_test.db"
    sqlite_url = f"sqlite:///{test_db.as_posix()}"

    engine = create_engine(sqlite_url)
    with engine.connect() as conn:
        conn.execute(
            text("""
                CREATE TABLE users (
                    id CHAR(32) PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    hashed_password VARCHAR(255) NOT NULL,
                    name VARCHAR(255) NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                );
            """)
        )
        conn.commit()

    with patch("app.config.settings.Settings.sqlalchemy_database_url", sqlite_url):
        command.upgrade(alembic_cfg, "013_create_evaluation_engine_tables")

        with engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (id, email, hashed_password, name, created_at) "
                    "VALUES ('11111111111111111111111111111111', 'dup@nextround.in', 'pw', 'Dup', CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO evidence_sources (id, user_id, source_type, source_uri, access_mode, access_status, created_at) "
                    "VALUES ('22222222222222222222222222222222', '11111111111111111111111111111111', 'GITHUB_REPOSITORY', 'https://github.com/a/b', 'PUBLIC', 'AVAILABLE', CURRENT_TIMESTAMP)"
                )
            )
            for item_id in (
                "33333333333333333333333333333333",
                "44444444444444444444444444444444",
            ):
                conn.execute(
                    text(
                        "INSERT INTO evidence_items (id, evidence_source_id, evidence_type, description, source_locator, observed_at, created_at) "
                        f"VALUES ('{item_id}', '22222222222222222222222222222222', 'CODE_ARTIFACT', 'dup', 'dup/locator', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    )
                )
            conn.commit()

        with pytest.raises(RuntimeError, match="uq_evidence_items_source_locator"):
            command.upgrade(alembic_cfg, "head")

        with engine.connect() as conn:
            count = conn.execute(
                text(
                    "SELECT COUNT(*) FROM evidence_items WHERE source_locator = 'dup/locator'"
                )
            ).scalar_one()
            assert count == 2


def test_migration_015_scopes_uniqueness_to_assessment_result_and_guards_downgrade(
    tmp_path: Path,
) -> None:
    """Verifies 014 -> 015 -> 014 -> 015 behavior, non-assessment duplicate allowance, assessment rejection, and safe downgrade."""
    from sqlalchemy.exc import IntegrityError

    backend_dir = Path(__file__).resolve().parent.parent
    ini_path = backend_dir / "alembic.ini"
    alembic_cfg = Config(str(ini_path))
    alembic_cfg.set_main_option("script_location", str(backend_dir / "migrations"))

    test_db = tmp_path / "migration_015_test.db"
    sqlite_url = f"sqlite:///{test_db.as_posix()}"

    engine = create_engine(sqlite_url)
    with engine.connect() as conn:
        conn.execute(
            text("""
                CREATE TABLE users (
                    id CHAR(32) PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    hashed_password VARCHAR(255) NOT NULL,
                    name VARCHAR(255) NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
                );
            """)
        )
        conn.commit()

    with patch("app.config.settings.Settings.sqlalchemy_database_url", sqlite_url):
        command.upgrade(alembic_cfg, "014_add_evidence_item_source_locator_unique")
        command.upgrade(alembic_cfg, "head")
        command.downgrade(alembic_cfg, "014_add_evidence_item_source_locator_unique")
        command.upgrade(alembic_cfg, "head")

        with engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO users (id, email, hashed_password, name, created_at) "
                    "VALUES ('11111111111111111111111111111111', 'm15@nextround.in', 'pw', 'M15', CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO evidence_sources (id, user_id, source_type, source_uri, access_mode, access_status, created_at) "
                    "VALUES ('22222222222222222222222222222222', '11111111111111111111111111111111', 'GITHUB_REPOSITORY', 'https://github.com/a/b', 'PUBLIC', 'AVAILABLE', CURRENT_TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO evidence_sources (id, user_id, source_type, source_uri, access_mode, access_status, created_at) "
                    "VALUES ('99999999999999999999999999999999', '11111111111111111111111111111111', 'ASSESSMENT', 'nextround://assessments/attempts/a1', 'INTERNAL', 'AVAILABLE', CURRENT_TIMESTAMP)"
                )
            )
            # Non-assessment duplicate locators must be allowed under 015
            for item_id in (
                "33333333333333333333333333333333",
                "44444444444444444444444444444444",
            ):
                conn.execute(
                    text(
                        "INSERT INTO evidence_items (id, evidence_source_id, evidence_type, description, source_locator, observed_at, created_at) "
                        f"VALUES ('{item_id}', '22222222222222222222222222222222', 'DOCUMENTATION', 'hist', 'README.md', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    )
                )
            conn.execute(
                text(
                    "INSERT INTO evidence_items (id, evidence_source_id, evidence_type, description, source_locator, observed_at, created_at) "
                    "VALUES ('55555555555555555555555555555555', '99999999999999999999999999999999', 'ASSESSMENT_RESULT', 'assess1', 'nextround://evaluations/runs/r1/tasks/t1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )
            conn.commit()

            # Duplicate ASSESSMENT_RESULT locator must be rejected
            with pytest.raises(IntegrityError):
                conn.execute(
                    text(
                        "INSERT INTO evidence_items (id, evidence_source_id, evidence_type, description, source_locator, observed_at, created_at) "
                        "VALUES ('66666666666666666666666666666666', '99999999999999999999999999999999', 'ASSESSMENT_RESULT', 'assess2', 'nextround://evaluations/runs/r1/tasks/t1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    )
                )
            conn.rollback()

        # Downgrade must fail safely with RuntimeError when historical non-assessment duplicates exist, leaving 015 intact
        with pytest.raises(RuntimeError, match="Cannot downgrade"):
            command.downgrade(
                alembic_cfg, "014_add_evidence_item_source_locator_unique"
            )

        # Assessment uniqueness must still be enforced after aborted downgrade
        with engine.connect() as conn:
            with pytest.raises(IntegrityError):
                conn.execute(
                    text(
                        "INSERT INTO evidence_items (id, evidence_source_id, evidence_type, description, source_locator, observed_at, created_at) "
                        "VALUES ('77777777777777777777777777777777', '99999999999999999999999999999999', 'ASSESSMENT_RESULT', 'assess3', 'nextround://evaluations/runs/r1/tasks/t1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    )
                )
            conn.rollback()

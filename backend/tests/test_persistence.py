"""Persistence, constraint, transaction, and Alembic migration tests."""

from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.storage.database import create_db_engine, create_session_factory
from app.storage.models import (
    ApprovalModel,
    Base,
    ProjectModel,
    ProjectVersionModel,
)


def test_alembic_upgrade_and_downgrade_reproducibility(tmp_path: Path) -> None:
    db_file = tmp_path / "alembic_test.sqlite"
    backend_dir = Path(__file__).resolve().parents[1]

    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file.as_posix()}")

    command.upgrade(cfg, "head")
    engine = create_db_engine(f"sqlite:///{db_file.as_posix()}")
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {"projects", "project_versions", "approvals", "workflow_executions"}.issubset(tables)
    pv_cols = {col["name"] for col in inspector.get_columns("project_versions")}
    assert "request_hash" in pv_cols
    we_cols = {col["name"] for col in inspector.get_columns("workflow_executions")}
    assert {"worker_id", "lease_expires_at"}.issubset(we_cols)
    engine.dispose()

    command.downgrade(cfg, "base")
    engine2 = create_db_engine(f"sqlite:///{db_file.as_posix()}")
    tables_after_down = set(inspect(engine2).get_table_names())
    assert "projects" not in tables_after_down
    engine2.dispose()

    command.upgrade(cfg, "head")
    engine3 = create_db_engine(f"sqlite:///{db_file.as_posix()}")
    assert "projects" in set(inspect(engine3).get_table_names())
    engine3.dispose()


def test_database_constraints_and_relationships(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'constraints.sqlite').as_posix()}"
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)

    try:
        # Invalid mode check constraint
        with pytest.raises(IntegrityError), session_factory() as session, session.begin():
            session.add(ProjectModel(title="Bad Mode", mode="invalid_mode"))

        # Valid project + duplicate version_number unique constraint
        with session_factory() as session, session.begin():
            project = ProjectModel(title="Valid Project", mode="simple")
            session.add(project)
            session.flush()
            project_id = project.id
            session.add(
                ProjectVersionModel(
                    project_id=project_id,
                    version_number=1,
                    brief_snapshot={"idea": "Solar microgrids"},
                )
            )

        with pytest.raises(IntegrityError), session_factory() as session, session.begin():
            session.add(
                ProjectVersionModel(
                    project_id=project_id,
                    version_number=1,
                    brief_snapshot={"idea": "Duplicate v1"},
                )
            )

        # Invalid approval decision check constraint
        with session_factory() as session:
            ver_id = session.query(ProjectVersionModel.id).filter_by(project_id=project_id).scalar()
        with pytest.raises(IntegrityError), session_factory() as session, session.begin():
            session.add(
                ApprovalModel(
                    project_id=project_id,
                    project_version_id=ver_id,
                    decision="maybe",
                )
            )
    finally:
        engine.dispose()


def test_transaction_rollback_preserves_clean_state(tmp_path: Path) -> None:
    db_url = f"sqlite:///{(tmp_path / 'rollback.sqlite').as_posix()}"
    engine = create_db_engine(db_url)
    Base.metadata.create_all(engine)
    session_factory = create_session_factory(engine)

    try:
        with pytest.raises(RuntimeError), session_factory() as session, session.begin():
            session.add(ProjectModel(title="Should Roll Back", mode="simple"))
            raise RuntimeError("Simulated mid-transaction failure")

        with session_factory() as session:
            assert session.query(ProjectModel).count() == 0
    finally:
        engine.dispose()

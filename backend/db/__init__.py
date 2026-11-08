"""RunRobin Database — SQLAlchemy session factory and initialization."""

import logging
import os

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

logger = logging.getLogger("runrobin")

# Lazy engine — created on first use
_engine = None
_SessionLocal = None


def _get_db_url():
    return os.getenv("DATABASE_URL", "sqlite:///data/runrobin.db")


def use_db():
    return os.getenv("RUNROBIN_USE_DB", "false").lower() == "true"


def _get_engine():
    global _engine
    if _engine is None:
        url = _get_db_url()
        if url.startswith("postgresql"):
            _engine = create_engine(
                url,
                pool_pre_ping=True,
                pool_size=5,
                max_overflow=5,
                pool_timeout=30,
                pool_recycle=1800,
            )
            logger.info("PostgreSQL engine created (pool_size=5, max_overflow=5)")
        else:
            _engine = create_engine(
                url,
                pool_pre_ping=True,
                connect_args={"check_same_thread": False},
            )
            # SQLite: enable WAL mode and foreign keys
            @event.listens_for(_engine, "connect")
            def _set_sqlite_pragma(dbapi_conn, _connection_record):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()
            logger.info("SQLite engine created (WAL mode)")
    return _engine


def _get_session_factory():
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(bind=_get_engine())
    return _SessionLocal


def get_db():
    """FastAPI dependency — yields a DB session, closes on exit."""
    session = _get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def init_db():
    """Create all tables + run Alembic migrations.

    REQ-450 (2026-05-26): production deploys were creating NEW tables via
    metadata.create_all but never running Alembic to ALTER existing tables.
    Result: REQ-449 added applications.draft_script as a new column, the
    code expected it, but production deploy didn't add it → 500s on every
    /applications request. Fix: run `alembic upgrade head` on startup so
    every revision is applied automatically when a new Cloud Run instance
    boots. Idempotent — Alembic skips already-applied revisions.

    Errors are logged but not raised — a migration failure shouldn't
    prevent the service from starting (then we can roll forward with a
    fix). create_all() still runs as a safety net for first-time setups.
    """
    from backend.db.models import Base
    from sqlalchemy import inspect as sa_inspect
    # REQ-606: do not pre-create future tables in a versioned historical schema.
    # Alembic must apply 002/003/etc. itself; otherwise create_all creates compile_cache
    # before 003 and the folder migration is stranded behind a duplicate-table error.
    if "alembic_version" not in sa_inspect(_get_engine()).get_table_names():
        Base.metadata.create_all(bind=_get_engine())
        logger.info("Database tables created")

    # REQ-450/451: run pending Alembic migrations on startup.
    #
    # REQ-451 fix: production tables were originally created by
    # Base.metadata.create_all (no alembic stamp). On first REQ-450 deploy
    # alembic saw no alembic_version table → tried to apply 001 from
    # scratch → CREATE TABLE conflict on already-existing organizations.
    # Fix: before upgrade, check if alembic_version exists. If not AND a
    # real app table exists, stamp at the last pre-new-column revision
    # (003 — last revision matching what create_all would have produced
    # pre-REQ-449) so the subsequent upgrade only applies 004+ forward.
    try:
        from pathlib import Path
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import inspect as sa_inspect
        repo_root = Path(__file__).resolve().parent.parent.parent
        ini_path = repo_root / "alembic.ini"
        if not ini_path.exists():
            logger.warning("alembic.ini not found at %s — skipping migrations", ini_path)
        else:
            cfg = Config(str(ini_path))
            cfg.set_main_option("sqlalchemy.url", _get_db_url())
            cfg.set_main_option("script_location", str(repo_root / "alembic"))

            # REQ-451: stamp existing-but-unstamped DBs at 003 before upgrade.
            insp = sa_inspect(_get_engine())
            tables = set(insp.get_table_names())
            if "alembic_version" not in tables and "applications" in tables:
                logger.info(
                    "Alembic stamp: existing tables found, no alembic_version "
                    "— stamping at 003 (last pre-REQ-449 revision)"
                )
                command.stamp(cfg, "003")
            command.upgrade(cfg, "head")
            logger.info("Alembic upgrade head completed")
    except Exception as exc:
        logger.error("Alembic upgrade failed: %s — continuing with startup", exc)


def reset_engine():
    """Reset engine and session factory (for tests)."""
    global _engine, _SessionLocal
    if _engine:
        _engine.dispose()
    _engine = None
    _SessionLocal = None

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
                max_overflow=10,
                pool_timeout=30,
                pool_recycle=1800,
            )
            logger.info("PostgreSQL engine created (pool_size=5, max_overflow=10)")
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
    """Create all tables (dev/test shortcut — production uses Alembic)."""
    from backend.db.models import Base
    Base.metadata.create_all(bind=_get_engine())
    logger.info("Database tables created (engine: %s)", _get_db_url().split("?")[0])


def reset_engine():
    """Reset engine and session factory (for tests)."""
    global _engine, _SessionLocal
    if _engine:
        _engine.dispose()
    _engine = None
    _SessionLocal = None

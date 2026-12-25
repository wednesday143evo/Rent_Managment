"""Database configuration and SQLite session management for Rent Management Dashboard."""

import os
from pathlib import Path
from typing import Generator

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker, Session

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ["RENT_DATA_DIR"]) if os.environ.get("RENT_DATA_DIR") else BASE_DIR
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "rent_management.db"

_env_db_url = os.environ.get("DATABASE_URL", "").strip()
if _env_db_url.startswith("postgres://"):
    _env_db_url = _env_db_url.replace("postgres://", "postgresql://", 1)

DATABASE_URL = _env_db_url or f"sqlite:///{DB_PATH.as_posix()}"
IS_SQLITE = DATABASE_URL.startswith("sqlite")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if IS_SQLITE else {},
    echo=False,
)


if IS_SQLITE:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        """Enable foreign key constraints on every SQLite connection."""
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    """Base declarative class for all ORM models."""


def ensure_sqlite_schema_updates() -> None:
    """Safely add newly introduced nullable columns on existing SQLite databases."""
    if not IS_SQLITE:
        return
    with engine.begin() as conn:
        cols = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(landlords)")).fetchall()
        }
        if "upi_id" not in cols:
            conn.execute(text("ALTER TABLE landlords ADD COLUMN upi_id VARCHAR(120)"))
        if "upi_account_name" not in cols:
            conn.execute(text("ALTER TABLE landlords ADD COLUMN upi_account_name VARCHAR(120)"))
        if "upi_qr_path" not in cols:
            conn.execute(text("ALTER TABLE landlords ADD COLUMN upi_qr_path VARCHAR(255)"))


def get_db() -> Generator[Session, None, None]:
    """Yield a scoped SQLAlchemy session and ensure closure after request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal: sessionmaker | None = None


def _normalise(url: str) -> str:
    # Render/Neon give postgres:// or postgresql://; use the psycopg (v3) driver.
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


def init_engine(url: str | None = None):
    global _engine, _SessionLocal
    url = _normalise(url or get_settings().database_url)
    kwargs = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    _engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):
        # SQLite ignores foreign keys unless asked; Postgres always enforces them.
        event.listen(_engine, "connect", lambda conn, _rec: conn.execute("PRAGMA foreign_keys=ON"))
    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    return _engine


def get_engine():
    return _engine or init_engine()


def SessionLocal() -> Session:
    if _SessionLocal is None:
        init_engine()
    return _SessionLocal()  # type: ignore[misc]


def get_db() -> Iterator[Session]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Columns added after the first release. create_all() makes new tables but never alters
# existing ones, so add missing columns here (safe to run on every start, SQLite or Postgres).
_ADDED_COLUMNS = {
    "knowledge_chunks": {"embedding": "TEXT", "embedding_model": "VARCHAR(80) DEFAULT ''"},
    "knowledge_sources": {"sync_source_id": "INTEGER", "remote_id": "VARCHAR(200) DEFAULT ''",
                          "remote_etag": "VARCHAR(200) DEFAULT ''", "applies_to_branches": "VARCHAR(300) DEFAULT ''",
                          "applies_to_employment": "VARCHAR(200) DEFAULT ''", "effective_date": "DATE"},
    "locations": {"code": "VARCHAR(20) DEFAULT ''", "short_name": "VARCHAR(60) DEFAULT ''",
                  "aliases": "VARCHAR(300) DEFAULT ''", "city": "VARCHAR(80) DEFAULT ''",
                  "state": "VARCHAR(80) DEFAULT ''", "country": "VARCHAR(80) DEFAULT 'India'",
                  "branch_head_id": "INTEGER", "seating_capacity": "INTEGER DEFAULT 0",
                  "working_hours": "VARCHAR(200) DEFAULT ''", "facilities": "TEXT DEFAULT ''",
                  "spare_laptops": "INTEGER DEFAULT 0", "phone": "VARCHAR(40) DEFAULT ''",
                  "is_hq": "BOOLEAN DEFAULT FALSE"},
    "employees": {"team": "VARCHAR(120) DEFAULT ''", "seat": "VARCHAR(30) DEFAULT ''"},
    "wfh_rules": {"location_id": "INTEGER"},
}


def ensure_columns(engine=None) -> list[str]:
    from sqlalchemy import inspect, text
    engine = engine or get_engine()
    added = []
    insp = inspect(engine)
    for table, cols in _ADDED_COLUMNS.items():
        if not insp.has_table(table):
            continue
        existing = {c["name"] for c in insp.get_columns(table)}
        for name, ddl in cols.items():
            if name not in existing:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
                added.append(f"{table}.{name}")
    return added

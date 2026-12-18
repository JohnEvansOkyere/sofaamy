"""SQLite database setup (SQLAlchemy 2.0)."""
import os

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, DeclarativeBase

load_dotenv()

# Default: SQLite file next to the backend package. Set SOFAAMY_DATABASE_URL
# to a postgresql:// URL (e.g. Supabase) for cloud deployment.
# On Vercel the filesystem is read-only except /tmp, so the SQLite fallback
# lives there (ephemeral — real deployments must set SOFAAMY_DATABASE_URL).
_default_sqlite = ("sqlite:////tmp/sofaamy.db" if os.environ.get("VERCEL")
                   else "sqlite:///./sofaamy.db")
SQLALCHEMY_DATABASE_URL = os.environ.get(
    "SOFAAMY_DATABASE_URL", _default_sqlite)
if SQLALCHEMY_DATABASE_URL.startswith("postgres://"):
    # Supabase/Heroku-style URLs; SQLAlchemy needs the postgresql:// scheme
    SQLALCHEMY_DATABASE_URL = SQLALCHEMY_DATABASE_URL.replace(
        "postgres://", "postgresql://", 1)

_is_sqlite = SQLALCHEMY_DATABASE_URL.startswith("sqlite")
engine = create_engine(
    SQLALCHEMY_DATABASE_URL,
    # SQLite + FastAPI needs check_same_thread; on Postgres, disable psycopg's
    # server-side prepared statements — Supabase's pooler can route each
    # transaction to a different backend, so "_pg3_N" statements go missing.
    connect_args=({"check_same_thread": False} if _is_sqlite
                  else {"prepare_threshold": None}),
    pool_pre_ping=not _is_sqlite,  # drop stale cloud connections
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

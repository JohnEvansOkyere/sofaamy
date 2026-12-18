"""Vercel build step: migrate the production database once per release.

Runs after dependencies install and before the deployment goes live
(`[tool.vercel.scripts] build` in pyproject.toml). If a migration fails the
build fails, so the previous deployment keeps serving. Preview builds skip it:
they share the production database.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

BASELINE = "0001"


def main() -> None:
    has_url = bool(os.environ.get("SOFAAMY_DATABASE_URL"))
    if os.environ.get("VERCEL_ENV") != "production":
        import alembic  # noqa: F401  (prove the build can import migration deps)
        print(f"build.py: VERCEL_ENV={os.environ.get('VERCEL_ENV')!r}, "
              f"database URL set: {has_url}, skipping migrations")
        return
    if not has_url:
        sys.exit("build.py: SOFAAMY_DATABASE_URL is not available at build time")

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect
    from sqlalchemy.orm import Session

    from app import lifecycle
    from app.database import engine

    from alembic.migration import MigrationContext

    cfg = Config(str(HERE / "alembic.ini"))
    with engine.connect() as conn:
        current = MigrationContext.configure(conn).get_current_revision()
    if current is None and "jobs" in set(inspect(engine).get_table_names()):
        # Database created before Alembic: its schema is the baseline.
        print("build.py: existing database without alembic_version, stamping baseline")
        command.stamp(cfg, BASELINE)
    command.upgrade(cfg, "head")

    with Session(engine) as db:
        added = lifecycle.ensure_engine_materials(db)
    print(f"build.py: migrations at head, {added} system materials added")


if __name__ == "__main__":
    main()

"""reconcile production schema drift

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-18 03:31:52.973084

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Production only: these differences exist because the pre-Alembic startup
# code added these columns with looser DDL than the models declare. A database
# built from 0001 already matches, so this is a no-op there. Data was checked
# before writing this (2026-12-18): no NULLs, no over-long values, no orphans.
FKS = [  # (constraint name, table)
    ("fk_technical_extractions_design_id", "technical_extractions"),
    ("fk_drawing_tasks_design_id", "drawing_tasks"),
    ("fk_production_releases_design_id", "production_releases"),
]
COLUMNS = [  # (table, column, existing type, model type, server default)
    ("projects", "released_to_qc_by", sa.TEXT(), sa.String(120), "''::text"),
    ("projects", "released_to_technical_by", sa.TEXT(), sa.String(120), "''::text"),
    ("quotes", "pricing_mode", sa.TEXT(), sa.String(10), "'auto'::text"),
    ("quotes", "extra_extraction_ids", sa.TEXT(), sa.TEXT(), "'[]'::text"),
    ("wa_conversations", "paused_by", sa.TEXT(), sa.String(80), "''::text"),
    ("wa_conversations", "escalation", sa.TEXT(), sa.TEXT(), "''::text"),
    ("wa_conversations", "agent_paused", sa.INTEGER(), sa.INTEGER(), "0"),
]


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _has_design_fk(table: str) -> bool:
    return any(
        fk["referred_table"] == "designs" and fk["constrained_columns"] == ["design_id"]
        for fk in sa.inspect(op.get_bind()).get_foreign_keys(table))


def upgrade() -> None:
    if not _is_postgres():
        return
    for name, table in FKS:
        if not _has_design_fk(table):
            op.create_foreign_key(name, table, "designs", ["design_id"], ["id"])
    for table, column, old, new, default in COLUMNS:
        op.alter_column(
            table, column, existing_type=old, type_=new, nullable=False,
            existing_server_default=sa.text(default))


def downgrade() -> None:
    if not _is_postgres():
        return
    for table, column, old, new, default in reversed(COLUMNS):
        op.alter_column(
            table, column, existing_type=new, type_=old, nullable=True,
            existing_server_default=sa.text(default))
    for name, table in reversed(FKS):
        op.drop_constraint(name, table, type_="foreignkey")

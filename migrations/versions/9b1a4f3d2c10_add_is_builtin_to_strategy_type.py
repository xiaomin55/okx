"""add is_builtin column to strategy_type model

Revision ID: 9b1a4f3d2c10
Revises: 78b83a7e3a61
Create Date: 2025-12-16 00:10:00.000000

"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError


revision = "9b1a4f3d2c10"
down_revision = "78b83a7e3a61"
branch_labels = None
depends_on = None


def upgrade():
    try:
        with op.batch_alter_table("strategy_type", schema=None) as batch_op:
            batch_op.add_column(sa.Column("is_builtin", sa.Boolean(), nullable=True))
    except OperationalError as e:
        msg = str(e).lower()
        if "duplicate column name" not in msg:
            raise e


def downgrade():
    with op.batch_alter_table("strategy_type", schema=None) as batch_op:
        batch_op.drop_column("is_builtin")

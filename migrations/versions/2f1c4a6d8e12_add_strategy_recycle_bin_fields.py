"""add strategy recycle bin fields

Revision ID: 2f1c4a6d8e12
Revises: 9b1a4f3d2c10
Create Date: 2026-01-19 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError


revision = "2f1c4a6d8e12"
down_revision = "9b1a4f3d2c10"
branch_labels = None
depends_on = None


def upgrade():
    try:
        with op.batch_alter_table("strategy", schema=None) as batch_op:
            batch_op.add_column(sa.Column("is_deleted", sa.Boolean(), nullable=True))
    except OperationalError as e:
        msg = str(e).lower()
        if "duplicate column name" not in msg:
            raise e

    try:
        with op.batch_alter_table("strategy", schema=None) as batch_op:
            batch_op.add_column(sa.Column("deleted_at", sa.DateTime(), nullable=True))
    except OperationalError as e:
        msg = str(e).lower()
        if "duplicate column name" not in msg:
            raise e


def downgrade():
    with op.batch_alter_table("strategy", schema=None) as batch_op:
        batch_op.drop_column("deleted_at")
        batch_op.drop_column("is_deleted")

"""Add is_admin column to user table

Revision ID: c28b18ec6cc0
Revises: 
Create Date: 2025-11-27 11:46:10.856796

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError


# revision identifiers, used by Alembic.
revision = 'c28b18ec6cc0'
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    try:
        with op.batch_alter_table('user', schema=None) as batch_op:
            batch_op.add_column(sa.Column('is_admin', sa.Boolean(), nullable=True))
    except OperationalError as e:
        msg = str(e).lower()
        if "duplicate column name" in msg:
            print("Column 'is_admin' already exists, skipping...")
        else:
            raise e


def downgrade():
    with op.batch_alter_table('user', schema=None) as batch_op:
        batch_op.drop_column('is_admin')

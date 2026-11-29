"""resale_after_sellout

Revision ID: e4b8c2d6a9f1
Revises: d7a3f9c1e2b8
Create Date: 2026-11-29 00:00:00.000000

An organiser can hold resale back until a tier has sold out on the
primary market. Off for every existing event (resale works as before).
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = 'e4b8c2d6a9f1'
down_revision: Union[str, None] = 'd7a3f9c1e2b8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "events",
        sa.Column("resale_after_sellout", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    with op.batch_alter_table("events") as batch:
        batch.drop_column("resale_after_sellout")

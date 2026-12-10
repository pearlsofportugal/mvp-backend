"""Add listing_changes

One row each time a scrape adds, changes, brings back or removes a listing, so it is possible to
see which listings moved and what changed. Purely additive: a new table, nothing existing is touched.
History starts empty; nothing is backfilled.

Revision ID: a3b4c5d6e7f8
Revises: e2f3a4b5c6d7
Create Date: 2026-12-10 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'a3b4c5d6e7f8'
down_revision: Union[str, None] = 'e2f3a4b5c6d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'listing_changes',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            'listing_id', postgresql.UUID(as_uuid=True),
            sa.ForeignKey('listings.id', ondelete='CASCADE'), nullable=False,
        ),
        sa.Column('scrape_job_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('source_partner', sa.String(length=50), nullable=True),
        sa.Column('change_type', sa.String(length=12), nullable=False),
        sa.Column(
            'changes', postgresql.JSONB(), nullable=True,
            comment='changed: {"price_amount": {"old": ..., "new": ...}}; removed: {"reason": "sold"}',
        ),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index('ix_listing_changes_listing_id', 'listing_changes', ['listing_id'])
    op.create_index('ix_listing_changes_scrape_job_id', 'listing_changes', ['scrape_job_id'])
    op.create_index('ix_listing_changes_source_partner', 'listing_changes', ['source_partner'])
    op.create_index('ix_listing_changes_created_at', 'listing_changes', ['created_at'])


def downgrade() -> None:
    op.drop_index('ix_listing_changes_created_at', table_name='listing_changes')
    op.drop_index('ix_listing_changes_source_partner', table_name='listing_changes')
    op.drop_index('ix_listing_changes_scrape_job_id', table_name='listing_changes')
    op.drop_index('ix_listing_changes_listing_id', table_name='listing_changes')
    op.drop_table('listing_changes')

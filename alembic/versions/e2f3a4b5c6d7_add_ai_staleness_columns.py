"""Add AI staleness / retry columns to listings and thinking_tokens to ai_usage_log

listings.ai_input_hash        hash of the prompt inputs the stored AI copy was written from (stale detection)
listings.ai_enriched_at       when the copy was last generated or confirmed
listings.ai_failed_attempts   consecutive failed enrichment attempts (retry backoff, 0 = healthy)
listings.ai_last_failed_at    time of the last failure
listings.ai_last_error        its message
ai_usage_log.thinking_tokens  the thinking share of output_tokens, to see where the tokens go

All additive. ai_failed_attempts is NOT NULL with a server default, which Postgres adds without
rewriting the table.

Revision ID: e2f3a4b5c6d7
Revises: d1e2f3a4b5c6
Create Date: 2026-12-09 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e2f3a4b5c6d7'
down_revision: Union[str, None] = 'd1e2f3a4b5c6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('listings', sa.Column('ai_input_hash', sa.String(length=64), nullable=True))
    op.add_column('listings', sa.Column('ai_enriched_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('listings', sa.Column('ai_failed_attempts', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('listings', sa.Column('ai_last_failed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('listings', sa.Column('ai_last_error', sa.Text(), nullable=True))
    op.add_column('ai_usage_log', sa.Column('thinking_tokens', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('ai_usage_log', 'thinking_tokens')
    op.drop_column('listings', 'ai_last_error')
    op.drop_column('listings', 'ai_last_failed_at')
    op.drop_column('listings', 'ai_failed_attempts')
    op.drop_column('listings', 'ai_enriched_at')
    op.drop_column('listings', 'ai_input_hash')

"""Operator safety net (ede1f4e): match.completed_at, audit_log; drop app_meta.

Revision ID: 0003_audit_log
Revises: 0002_tv_session_device
Create Date: 2026-12-03

* match.completed_at (nullable): when a result was recorded; "undo last
  result" uses it. NULL for byes and for results from before this column.
* audit_log table + indexes on created_at, action, tournament_id, match_id.
  tournament_id/match_id deliberately have no foreign key, so the history
  survives deleting a tournament.
* app_meta is dropped: its only job was recording that the one-off
  unescape_stored_text_v1 data migration ran, and that is now part of
  0001_baseline, which Alembic never runs twice.

Every step checks the live schema first: a database created by ede1f4e's
models (create_all) already has completed_at and audit_log.

Downgrade is NOT supported: restore a database backup instead.
"""
import sqlalchemy as sa
from alembic import op

revision = '0003_audit_log'
down_revision = '0002_tv_session_device'
branch_labels = None
depends_on = None

AUDIT_INDEXES = ('created_at', 'action', 'tournament_id', 'match_id')


def upgrade():
    insp = sa.inspect(op.get_bind())
    tables = set(insp.get_table_names())

    if 'match' in tables and 'completed_at' not in {c['name'] for c in insp.get_columns('match')}:
        op.add_column('match', sa.Column('completed_at', sa.DateTime(), nullable=True))

    if 'audit_log' not in tables:
        op.create_table(
            'audit_log',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('created_at', sa.DateTime(), nullable=True),
            sa.Column('actor', sa.String(100), nullable=True),
            sa.Column('source', sa.String(20), nullable=True),
            sa.Column('action', sa.String(50), nullable=True),
            sa.Column('tournament_id', sa.Integer(), nullable=True),
            sa.Column('match_id', sa.Integer(), nullable=True),
            sa.Column('summary', sa.String(300), nullable=True),
            sa.Column('details', sa.Text(), nullable=True),
        )
        existing = set()
    else:
        existing = {tuple(i['column_names']) for i in insp.get_indexes('audit_log')}
    for column in AUDIT_INDEXES:
        if (column,) not in existing:
            op.create_index(f'ix_audit_log_{column}', 'audit_log', [column])

    if 'app_meta' in tables:
        op.drop_table('app_meta')


def downgrade():
    raise NotImplementedError('Downgrade is not supported: restore a database backup instead.')

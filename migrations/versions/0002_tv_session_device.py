"""TVSession becomes a device record (bece0b2).

Revision ID: 0002_tv_session_device
Revises: 0001_baseline
Create Date: 2026-12-03

What a TV shows now comes from its tournament's DisplayState, so the per-TV
display columns go: winner_team_id (with its foreign key to team, dropped
first: while it exists, deleting a team an old TV once showed as the winner
fails), mode, custom_message, show_players and socket_id. Each is dropped
only if present (a database created by bece0b2+ models never had them).

On PostgreSQL the foreign key has whatever name the database generated, so
it is looked up with the inspector. SQLite can't drop columns that a
constraint uses, so there the table is rebuilt in batch mode, which leaves
out constraints on the dropped columns.

Downgrade is NOT supported: restore a database backup instead.
"""
import sqlalchemy as sa
from alembic import op

revision = '0002_tv_session_device'
down_revision = '0001_baseline'
branch_labels = None
depends_on = None

DROPPED = ('winner_team_id', 'mode', 'custom_message', 'show_players', 'socket_id')


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if 'tv_session' not in insp.get_table_names():
        return
    present = [c for c in DROPPED if c in {col['name'] for col in insp.get_columns('tv_session')}]
    if not present:
        return

    if bind.dialect.name == 'sqlite':
        with op.batch_alter_table('tv_session', recreate='always') as batch:
            for column in present:
                batch.drop_column(column)
        return

    for fk in insp.get_foreign_keys('tv_session'):
        if 'winner_team_id' in fk['constrained_columns'] and fk.get('name'):
            op.drop_constraint(fk['name'], 'tv_session', type_='foreignkey')
    for column in present:
        op.drop_column('tv_session', column)


def downgrade():
    raise NotImplementedError('Downgrade is not supported: restore a database backup instead.')

"""Baseline: bring any pre-migration database to the 6cd2974 schema.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-03

Databases created before migrations existed have no alembic_version table, so
every one of them enters here: an empty database, one made by create_all()
from the f351f40 or 2a9c9b2 models (production), or one from this branch's
6cd2974..ede1f4e models, possibly patched at startup by the old
app/schema.py (which added columns without their foreign keys). So this
revision inspects the live schema before every step and only ever adds,
widens or relaxes; it never drops a column or a row:

* creates each missing table from the frozen definitions below (deliberately
  NOT imported from app.models, which keep changing);
* adds each missing column (all nullable, so populated tables are fine);
* widens VARCHARs that older models declared shorter (f351f40: team.name 8,
  team.player1/2 10, admin.password_hash 128 - Postgres rejects the current
  values, e.g. a 162-character scrypt hash);
* makes NOT NULL columns nullable when the models no longer require a value
  (including columns the models no longer have at all, so INSERTs keep
  working);
* replaces f351f40's global UNIQUE(team.name) with
  UNIQUE(name, tournament_id), so two tournaments can have a team of the same
  name;
* adds missing foreign keys (references to rows that no longer exist are
  set to NULL first, or Postgres would refuse the constraint) and indexes;
* runs the one-off data migration that undoes the old html.escape() of
  stored text (unescape_stored_text_v1) unless the app_meta table records
  it as done.

Downgrade is NOT supported (there is no older migration-managed schema to go
back to): restore the backup instead.
"""
import logging
import re

import sqlalchemy as sa
from alembic import op

revision = '0001_baseline'
down_revision = None
branch_labels = None
depends_on = None

# Not under 'alembic' (only a NullHandler there when alembic.ini's logging
# isn't applied, as in the startup upgrade): warnings about changed data
# must reach the log
log = logging.getLogger('app.migrations')

UNESCAPE_KEY = 'unescape_stored_text_v1'

# --------------------------------------------------------------------------
# Frozen schema of the 6cd2974 models (git show 6cd2974:app/models.py)
# --------------------------------------------------------------------------
meta = sa.MetaData()

sa.Table(
    'admin', meta,
    sa.Column('id', sa.Integer, primary_key=True),
    sa.Column('username', sa.String(80), nullable=False, unique=True),
    sa.Column('password_hash', sa.String(256), nullable=True),
    sa.Column('created_at', sa.DateTime, nullable=True),
    sa.Column('is_active', sa.Boolean, nullable=True),
)

sa.Table(
    'tournament', meta,
    sa.Column('id', sa.Integer, primary_key=True),
    sa.Column('name', sa.String(100), nullable=False),
    sa.Column('description', sa.Text, nullable=True),
    sa.Column('created_at', sa.DateTime, nullable=True),
    sa.Column('owner_id', sa.Integer, sa.ForeignKey('admin.id'), nullable=True),
    sa.Column('registration_code', sa.String(20), nullable=True),
    sa.Column('registration_open', sa.Boolean, nullable=True),
    sa.Column('registration_deadline', sa.DateTime, nullable=True),
    sa.Column('max_teams', sa.Integer, nullable=True),
    sa.Column('min_teams', sa.Integer, nullable=True),
    sa.Column('require_confirmation', sa.Boolean, nullable=True),
    sa.Column('require_email', sa.Boolean, nullable=True),
    sa.Column('require_player_names', sa.Boolean, nullable=True),
    sa.Column('is_active', sa.Boolean, nullable=True),
    sa.Column('status', sa.String(20), nullable=True),
    sa.Column('timer_duration', sa.Integer, nullable=True),
    sa.Column('format', sa.String(50), nullable=True),
    sa.Column('current_phase', sa.String(50), nullable=True),
    sa.Column('event_date', sa.DateTime, nullable=True),
    sa.Column('location', sa.String(200), nullable=True),
)

sa.Table(
    'team', meta,
    sa.Column('id', sa.Integer, primary_key=True),
    sa.Column('name', sa.String(20), nullable=False),
    sa.Column('player1', sa.String(30), nullable=False),
    sa.Column('player2', sa.String(30), nullable=False),
    sa.Column('tournament_id', sa.Integer, sa.ForeignKey('tournament.id'), nullable=True, index=True),
    sa.Column('email', sa.String(100), nullable=True),
    sa.Column('phone', sa.String(20), nullable=True),
    sa.Column('registered_at', sa.DateTime, nullable=True),
    sa.Column('registration_ip', sa.String(45), nullable=True),
    sa.Column('is_confirmed', sa.Boolean, nullable=True),
    sa.Column('is_checked_in', sa.Boolean, nullable=True),
    sa.Column('seed', sa.Integer, nullable=True),
    sa.Column('created_at', sa.DateTime, nullable=True),
    sa.UniqueConstraint('name', 'tournament_id', name='unique_team_per_tournament'),
)

sa.Table(
    'match', meta,
    sa.Column('id', sa.Integer, primary_key=True),
    sa.Column('tournament_id', sa.Integer, sa.ForeignKey('tournament.id'), nullable=False, index=True),
    sa.Column('round_number', sa.Integer, nullable=False),
    sa.Column('match_number', sa.Integer, nullable=False),
    sa.Column('team1_id', sa.Integer, sa.ForeignKey('team.id'), nullable=True),
    sa.Column('team2_id', sa.Integer, sa.ForeignKey('team.id'), nullable=True),
    sa.Column('team1_score', sa.Integer, nullable=True),
    sa.Column('team2_score', sa.Integer, nullable=True),
    sa.Column('winner_id', sa.Integer, sa.ForeignKey('team.id'), nullable=True),
    sa.Column('is_current', sa.Boolean, nullable=True),
    sa.Column('is_completed', sa.Boolean, nullable=True),
    sa.Column('next_match_id', sa.Integer, sa.ForeignKey('match.id'), nullable=True),
    sa.Column('next_slot', sa.Integer, nullable=True),
    sa.Column('loser_next_match_id', sa.Integer, sa.ForeignKey('match.id'), nullable=True),
    sa.Column('loser_next_slot', sa.Integer, nullable=True),
    sa.Column('match_type', sa.String(50), nullable=True),
    sa.Column('group_name', sa.String(50), nullable=True),
)

sa.Table(
    'tv_session', meta,
    sa.Column('id', sa.Integer, primary_key=True),
    sa.Column('code', sa.String(6), nullable=False, unique=True),
    sa.Column('tournament_id', sa.Integer, sa.ForeignKey('tournament.id'), nullable=True),
    sa.Column('socket_id', sa.String(100), nullable=True),
    sa.Column('created_at', sa.DateTime, nullable=True),
    sa.Column('last_seen', sa.DateTime, nullable=True),
    sa.Column('is_active', sa.Boolean, nullable=True),
    sa.Column('mode', sa.String(50), nullable=True),
    sa.Column('custom_message', sa.String(500), nullable=True),
    sa.Column('winner_team_id', sa.Integer, sa.ForeignKey('team.id'), nullable=True),
    sa.Column('show_players', sa.Boolean, nullable=True),
)

sa.Table(
    'display_state', meta,
    sa.Column('id', sa.Integer, primary_key=True),
    sa.Column('mode', sa.String(50), nullable=True),
    sa.Column('tournament_id', sa.Integer, sa.ForeignKey('tournament.id'), nullable=True),
    sa.Column('match_id', sa.Integer, sa.ForeignKey('match.id'), nullable=True),
    sa.Column('custom_message', sa.String(500), nullable=True),
    sa.Column('show_players', sa.Boolean, nullable=True),
    sa.Column('theme', sa.String(50), nullable=True),
    sa.Column('winner_team_id', sa.Integer, sa.ForeignKey('team.id'), nullable=True),
    sa.Column('timer_started_at', sa.DateTime, nullable=True),
    sa.Column('timer_duration', sa.Integer, nullable=True),
    sa.Column('updated_at', sa.DateTime, nullable=True),
)

sa.Table(
    'app_meta', meta,
    sa.Column('key', sa.String(100), primary_key=True),
    sa.Column('value', sa.String(500), nullable=True),
)

sa.Table(
    'api_token', meta,
    sa.Column('id', sa.Integer, primary_key=True),
    sa.Column('token_hash', sa.String(128), nullable=False, unique=True),
    sa.Column('token_prefix', sa.String(8), nullable=False),
    sa.Column('name', sa.String(80), nullable=False),
    sa.Column('admin_id', sa.Integer, sa.ForeignKey('admin.id'), nullable=False),
    sa.Column('tournament_id', sa.Integer, sa.ForeignKey('tournament.id'), nullable=True),
    sa.Column('permissions', sa.String(500), nullable=True),
    sa.Column('is_active', sa.Boolean, nullable=True),
    sa.Column('last_used', sa.DateTime, nullable=True),
    sa.Column('request_count', sa.Integer, nullable=True),
    sa.Column('created_at', sa.DateTime, nullable=True),
    sa.Column('expires_at', sa.DateTime, nullable=True),
)

# What the old sanitize_*() helpers' html.escape(quote=True) produced (and
# markupsafe's numeric forms), semicolon required. Deliberately NOT
# html.unescape(): public registration stored raw text, and html.unescape
# also decodes legacy entities without a semicolon ('Bots&nothing' ->
# 'Bots' + NOT SIGN + 'hing', 'Team&ltd' -> 'Team<d').
ESCAPES = {'&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"',
           '&#x27;': "'", '&#39;': "'", '&#34;': '"'}
ESCAPE_RE = re.compile('|'.join(re.escape(e) for e in ESCAPES))


def unescape_html_escape(value):
    """Undo one html.escape(): one left-to-right pass, so '&amp;lt;' (an
    escaped '&lt;') becomes '&lt;', not '<'."""
    return ESCAPE_RE.sub(lambda m: ESCAPES[m.group(0)], value)


# Text the old versions HTML-escaped before saving (see unescape below)
ESCAPED_TEXT = {
    'team': ('name', 'player1', 'player2'),
    'tournament': ('name', 'description', 'location'),
    'display_state': ('custom_message',),
}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _inspector():
    # A fresh inspector every time: they cache, and the schema keeps changing
    return sa.inspect(op.get_bind())


def _is_sqlite():
    return op.get_bind().dialect.name == 'sqlite'


def _column_to_add(column):
    """A detached, nullable copy of a frozen column for ADD COLUMN on a table
    that may already have rows (its foreign key is added separately)."""
    return sa.Column(column.name, column.type, nullable=True)


def _fk_sig(column_names, referred_table, referred_columns):
    return (tuple(column_names), referred_table, tuple(referred_columns))


def _create_table(table):
    op.create_table(
        table.name,
        *[sa.Column(c.name, c.type, *[sa.ForeignKey(fk.target_fullname) for fk in c.foreign_keys],
                    primary_key=c.primary_key, nullable=c.nullable, unique=c.unique)
          for c in table.columns],
        *[sa.UniqueConstraint(*[c.name for c in uq.columns], name=uq.name)
          for uq in table.constraints
          if isinstance(uq, sa.UniqueConstraint) and uq.name],
    )
    log.info('baseline: created table %s', table.name)


def _null_dangling(table, column, referred_table, referred_column):
    """Clear references to rows that no longer exist so the foreign key can be
    added (the old schema.py added these columns without one)."""
    t = sa.table(table, sa.column(column))
    r = sa.table(referred_table, sa.column(referred_column))
    result = op.get_bind().execute(
        t.update()
        .where(t.c[column].is_not(None))
        .where(t.c[column].not_in(sa.select(r.c[referred_column]).scalar_subquery()))
        .values({column: None}))
    if result.rowcount:
        log.warning('baseline: cleared %d dangling %s.%s references', result.rowcount, table, column)


def _ensure_table(table):
    insp = _inspector()
    db_cols = {c['name']: c for c in insp.get_columns(table.name)}
    frozen_names = {c.name for c in table.columns}

    missing_cols = [c for c in table.columns if c.name not in db_cols]

    widen = []
    for c in table.columns:
        if c.name in db_cols and isinstance(c.type, sa.String) and c.type.length:
            have = getattr(db_cols[c.name]['type'], 'length', None)
            if have is not None and have < c.type.length:
                widen.append(c)

    relax = []  # NOT NULL in the database, nullable (or gone) in the models
    for name, info in db_cols.items():
        if info['nullable'] or info.get('default') is not None:
            continue
        if name in frozen_names:
            c = table.c[name]
            if c.nullable and not c.primary_key:
                relax.append((name, info['type']))
        elif not info.get('primary_key'):
            relax.append((name, info['type']))

    frozen_uniques = {frozenset(c.name for c in uq.columns): uq for uq in table.constraints
                      if isinstance(uq, sa.UniqueConstraint)}
    db_uniques = insp.get_unique_constraints(table.name)
    db_unique_sets = {frozenset(u['column_names']) for u in db_uniques}
    drop_uniques = [u for u in db_uniques if frozenset(u['column_names']) not in frozen_uniques]
    add_uniques = [uq for cols, uq in frozen_uniques.items() if cols not in db_unique_sets]

    db_fks = {_fk_sig(f['constrained_columns'], f['referred_table'], f['referred_columns'])
              for f in insp.get_foreign_keys(table.name)}
    missing_fks = []
    for fk in table.foreign_key_constraints:
        sig = _fk_sig([c.name for c in fk.columns], fk.referred_table.name,
                      [e.column.name for e in fk.elements])
        if sig in db_fks:
            continue
        # A column that's being added carries its FK with it (see below)
        if all(c.name not in db_cols for c in fk.columns):
            continue
        missing_fks.append(sig)

    if not (missing_cols or widen or relax or drop_uniques or add_uniques or missing_fks):
        return

    for cols, ref_table, ref_cols in missing_fks:
        if len(cols) == 1 and table.c[cols[0]].nullable:
            _null_dangling(table.name, cols[0], ref_table, ref_cols[0])

    if _is_sqlite():
        _alter_sqlite(table, missing_cols, widen, relax, drop_uniques, add_uniques, missing_fks)
    else:
        _alter_generic(table, missing_cols, widen, relax, drop_uniques, add_uniques, missing_fks)

    log.info('baseline: %s: added %s, widened %s, made nullable %s, dropped unique %s, '
             'added unique %s, added FKs %s', table.name,
             [c.name for c in missing_cols], [c.name for c in widen], [n for n, _ in relax],
             [u['column_names'] for u in drop_uniques],
             [sorted(c.name for c in uq.columns) for uq in add_uniques],
             [cols for cols, _, _ in missing_fks])


def _uq_name(table_name, column_names):
    return 'uq_%s_%s' % (table_name, '_'.join(column_names))


def _alter_sqlite(table, missing_cols, widen, relax, drop_uniques, add_uniques, missing_fks):
    structural = widen or relax or drop_uniques or add_uniques or missing_fks or any(
        c.foreign_keys for c in missing_cols)
    if not structural:
        # Plain nullable columns: SQLite's ALTER TABLE ADD COLUMN is enough
        for c in missing_cols:
            op.add_column(table.name, _column_to_add(c))
        return

    # Otherwise rebuild the table (copy rows into a new table, swap). The
    # naming convention only names the *reflected* unnamed constraints, so the
    # old unnamed UNIQUE(name) can be dropped by name.
    convention = {
        'uq': 'uq_%(table_name)s_%(column_0_N_name)s',
        'fk': 'fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s',
    }
    with op.batch_alter_table(table.name, recreate='always', naming_convention=convention) as batch:
        for u in drop_uniques:
            batch.drop_constraint(u['name'] or _uq_name(table.name, u['column_names']), type_='unique')
        for c in missing_cols:
            batch.add_column(_column_to_add(c))
        for c in widen:
            batch.alter_column(c.name, type_=c.type)
        for name, existing_type in relax:
            batch.alter_column(name, nullable=True, existing_type=existing_type)
        for uq in add_uniques:
            cols = [c.name for c in uq.columns]
            batch.create_unique_constraint(uq.name or _uq_name(table.name, cols), cols)
        fk_targets = list(missing_fks) + [
            ((c.name,), fk.column.table.name, (fk.column.name,))
            for c in missing_cols for fk in c.foreign_keys]
        for cols, ref_table, ref_cols in fk_targets:
            batch.create_foreign_key('fk_%s_%s_%s' % (table.name, '_'.join(cols), ref_table),
                                     ref_table, list(cols), list(ref_cols))


def _alter_generic(table, missing_cols, widen, relax, drop_uniques, add_uniques, missing_fks):
    """PostgreSQL (and other databases with a full ALTER TABLE). Unnamed
    constraints get the database's own names, like create_all() gives them."""
    for u in drop_uniques:
        op.drop_constraint(u['name'], table.name, type_='unique')
    for c in missing_cols:
        op.add_column(table.name, _column_to_add(c))
    for c in widen:
        op.alter_column(table.name, c.name, type_=c.type)
    for name, existing_type in relax:
        op.alter_column(table.name, name, nullable=True, existing_type=existing_type)
    for uq in add_uniques:
        op.create_unique_constraint(uq.name, table.name, [c.name for c in uq.columns])
    fk_targets = list(missing_fks) + [
        ((c.name,), fk.column.table.name, (fk.column.name,))
        for c in missing_cols for fk in c.foreign_keys]
    for cols, ref_table, ref_cols in fk_targets:
        op.create_foreign_key(None, table.name, ref_table, list(cols), list(ref_cols))


def _ensure_indexes(table):
    insp = _inspector()
    existing = insp.get_indexes(table.name)
    names = {i['name'] for i in existing}
    col_sets = {tuple(i['column_names']) for i in existing}
    for index in table.indexes:
        cols = tuple(c.name for c in index.columns)
        if index.name in names or cols in col_sets:
            continue
        op.create_index(index.name, table.name, list(cols), unique=index.unique)
        log.info('baseline: created index %s', index.name)


# --------------------------------------------------------------------------
# data migration: unescape_stored_text_v1
# --------------------------------------------------------------------------
def _unescape_already_done(table_names):
    if 'app_meta' not in table_names:
        return False
    app_meta = sa.table('app_meta', sa.column('key'), sa.column('value'))
    row = op.get_bind().execute(
        sa.select(app_meta.c.key).where(app_meta.c.key == UNESCAPE_KEY)).first()
    return row is not None


def _unescape_stored_text():
    """Older versions HTML-escaped user text before saving it, so "R&D" was
    stored as "R&amp;D" and displayed that way. Restore the original text
    (text stored raw, e.g. by public registration, is only changed if it
    literally contains one of the ESCAPES)."""
    bind = op.get_bind()
    changed = 0
    for table_name, columns in ESCAPED_TEXT.items():
        t = sa.table(table_name, sa.column('id'), *[sa.column(c) for c in columns])
        rows = bind.execute(sa.select(t.c.id, *[t.c[c] for c in columns]).order_by(t.c.id)).all()
        for row in rows:
            values = {}
            for c in columns:
                value = getattr(row, c)
                if value and '&' in value:
                    restored = unescape_html_escape(value)
                    if restored != value:
                        values[c] = restored
            if not values:
                continue
            if table_name == 'team' and 'name' in values and _team_name_taken(row.id, values['name']):
                log.warning('baseline: left team %s name %r escaped: %r already exists '
                            'in its tournament', row.id, getattr(row, 'name'), values['name'])
                del values['name']
                if not values:
                    continue
            bind.execute(t.update().where(t.c.id == row.id).values(values))
            changed += len(values)
    if changed:
        log.info('baseline: un-escaped %d stored text values', changed)


def _team_name_taken(team_id, name):
    """Unescaping must not break UNIQUE(name, tournament_id)."""
    team = sa.table('team', sa.column('id'), sa.column('name'), sa.column('tournament_id'))
    bind = op.get_bind()
    tournament_id = bind.execute(sa.select(team.c.tournament_id).where(team.c.id == team_id)).scalar()
    if tournament_id is None:
        return False  # NULLs never collide in a unique constraint
    clash = bind.execute(sa.select(team.c.id).where(
        team.c.name == name, team.c.tournament_id == tournament_id, team.c.id != team_id)).first()
    return clash is not None


def _mark_unescape_done():
    app_meta = sa.table('app_meta', sa.column('key'), sa.column('value'))
    op.get_bind().execute(app_meta.insert().values(key=UNESCAPE_KEY, value='done'))


# --------------------------------------------------------------------------
def upgrade():
    existing_tables = set(_inspector().get_table_names())
    unescape_done = _unescape_already_done(existing_tables)

    for table in meta.sorted_tables:
        if table.name not in existing_tables:
            _create_table(table)
        else:
            _ensure_table(table)
        _ensure_indexes(table)

    if not unescape_done:
        _unescape_stored_text()
        _mark_unescape_done()


def downgrade():
    raise NotImplementedError(
        'Downgrading past the baseline is not supported: restore a database backup instead.')

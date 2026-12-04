"""Regenerate the frozen legacy-database fixtures used by tests/test_migrations.py.

    python tests/fixtures/generate_legacy_fixtures.py

Not run by the tests (they only read the .sql files, so they don't need git
history). For each old commit it loads that commit's app/models.py from git
into a throwaway Flask-SQLAlchemy metadata, emits the DDL create_all() would
run (SQLite and PostgreSQL dialects differ), and appends a set of realistic
rows restricted to the columns that version had.

Variants:
  f351f40            initial models
  2a9c9b2            main / production models
  2a9c9b2_schemapy   a 2a9c9b2 database that this branch's 6cd2974 code
                     upgraded with the old app/schema.py: columns added by
                     ALTER TABLE without their foreign keys, two indexes,
                     app_meta recording the unescape as done
  6cd2974, bece0b2, ede1f4e   create_all() of those models (with app_meta done)
"""
import datetime as dt
import os
import subprocess
import sys

import sqlalchemy as sa
from flask_sqlalchemy import SQLAlchemy

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
DIALECTS = ('sqlite', 'postgresql')


def load_models(rev):
    source = subprocess.check_output(['git', 'show', f'{rev}:app/models.py'], cwd=REPO, text=True)
    fake_db = SQLAlchemy()
    namespace = {'__name__': f'legacy_models_{rev}', 'db': fake_db}
    exec(compile(source.replace('from app import db', ''), f'{rev}:app/models.py', 'exec'), namespace)
    return fake_db.metadata


def ddl(metadata, dialect_name):
    out = []
    engine = sa.create_mock_engine(f'{dialect_name}://',
                                   lambda sql, *a, **k: out.append(str(sql.compile(dialect=engine.dialect)).strip()))
    metadata.create_all(engine, checkfirst=False)
    return [s + ';' for s in out]


# A superset of every version's columns; each fixture keeps what existed.
# Text that old versions HTML-escaped is stored escaped.
TS = dt.datetime(2025, 3, 1, 9, 0, 0)
ROWS = [
    ('admin', dict(id=1, username='admin', password_hash=None, created_at=TS, is_active=True)),
    ('admin', dict(id=2, username='scorer', password_hash=None, created_at=TS, is_active=True)),
    ('tournament', dict(id=1, name='R&amp;D Cup', description='Bots &amp; more', created_at=TS,
                        owner_id=1, registration_code='ABC234', registration_open=False,
                        max_teams=16, min_teams=4, require_confirmation=False, require_email=False,
                        require_player_names=False, is_active=True, status='in_progress',
                        timer_duration=150, format='single_elimination', current_phase='group',
                        location='Hall &quot;B&quot;')),
    ('tournament', dict(id=2, name='Spring &quot;Open&quot;', created_at=TS, owner_id=1,
                        registration_open=True, max_teams=8, is_active=True, status='registration',
                        timer_duration=120, format='double_elimination', current_phase='registration')),
    # f351f40: team.name VARCHAR(8) globally UNIQUE, players VARCHAR(10)
    ('team', dict(id=1, name='R&amp;D', player1='Al &amp; B', player2='Cy', tournament_id=1,
                  is_confirmed=True, is_checked_in=True, seed=1, created_at=TS, registered_at=TS)),
    ('team', dict(id=2, name='O&#x27;s', player1='O&#39;Hara', player2='Di', tournament_id=1,
                  is_confirmed=True, seed=2, created_at=TS, registered_at=TS)),
    ('team', dict(id=3, name='Q"Bot"', player1='Ed', player2='Flo', tournament_id=1,
                  is_confirmed=True, seed=3, created_at=TS, registered_at=TS)),
    ('team', dict(id=4, name='Bolt', player1='Gus', player2='Hal', tournament_id=1,
                  is_confirmed=True, seed=4, created_at=TS, registered_at=TS)),
    ('team', dict(id=5, name='Spare', player1='Ivy', player2='Jo', tournament_id=2,
                  is_confirmed=True, created_at=TS, registered_at=TS)),
    # final first: Postgres checks next_match_id immediately
    ('match', dict(id=3, tournament_id=1, round_number=2, match_number=1, team1_id=1, team2_id=4,
                   team1_score=0, team2_score=0, is_current=True, is_completed=False,
                   match_type='bracket')),
    ('match', dict(id=1, tournament_id=1, round_number=1, match_number=1, team1_id=1, team2_id=2,
                   team1_score=3, team2_score=1, winner_id=1, is_current=False, is_completed=True,
                   next_match_id=3, next_slot=1, match_type='bracket',
                   completed_at=dt.datetime(2025, 3, 1, 10, 0))),
    ('match', dict(id=2, tournament_id=1, round_number=1, match_number=2, team1_id=3, team2_id=4,
                   team1_score=0, team2_score=2, winner_id=4, is_current=False, is_completed=True,
                   next_match_id=3, next_slot=2, match_type='bracket',
                   completed_at=dt.datetime(2025, 3, 1, 10, 30))),
    ('tv_session', dict(id=1, code='ABC234', tournament_id=1, socket_id='sid-1', created_at=TS,
                        last_seen=TS, is_active=True, mode='winner', custom_message='Go &amp; win',
                        winner_team_id=1, show_players=True)),
    # the only reference to team 5: deleting team 5 must work after upgrading
    ('tv_session', dict(id=2, code='XYZ789', tournament_id=2, socket_id=None, created_at=TS,
                        last_seen=TS, is_active=True, mode='scoreboard', custom_message=None,
                        winner_team_id=5, show_players=False)),
    ('display_state', dict(id=1, tournament_id=1, mode='scoreboard', match_id=3,
                           custom_message='Fish &amp; Chips', show_players=True, theme='dark-orange',
                           winner_team_id=4, updated_at=TS)),
    ('api_token', dict(id=1, token_hash='a' * 64, token_prefix='abcd1234', name='Robot &amp; Co',
                       admin_id=1, tournament_id=1, permissions="['score:write', 'match:read']",
                       is_active=True, request_count=3, created_at=TS)),
    ('app_meta', dict(key='unescape_stored_text_v1', value='done')),
    ('audit_log', dict(id=1, created_at=TS, actor='admin', source='admin', action='match.complete',
                       tournament_id=1, match_id=1, summary='R&amp;D beat O&#x27;s 3-1',
                       details='{"score": [3, 1]}')),
]


# Only in the schema.py-patched variant: display_state.winner_team_id had no
# foreign key there, so it can point at a team that was deleted since.
EXTRA_ROWS = {
    '2a9c9b2_schemapy': [
        ('display_state', dict(id=2, tournament_id=2, mode='winner', winner_team_id=99,
                               show_players=True, updated_at=TS)),
    ],
}


def literal(value):
    if value is None:
        return 'NULL'
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, int):
        return str(value)
    if isinstance(value, dt.datetime):
        return "'%s'" % value.strftime('%Y-%m-%d %H:%M:%S')
    return "'%s'" % str(value).replace("'", "''")


def inserts(columns_by_table, dialect, variant):
    prep = dialect.identifier_preparer
    out = []
    for table, row in ROWS + EXTRA_ROWS.get(variant, []):
        cols = columns_by_table.get(table)
        if cols is None:
            continue
        kept = [(k, v) for k, v in row.items() if k in cols]
        out.append('INSERT INTO %s (%s) VALUES (%s);' % (
            prep.quote(table), ', '.join(prep.quote(k) for k, _ in kept),
            ', '.join(literal(v) for _, v in kept)))
    if dialect.name == 'postgresql':
        for table, cols in columns_by_table.items():
            if 'id' in cols:
                out.append("SELECT setval(pg_get_serial_sequence('%s', 'id'), "
                           "(SELECT COALESCE(MAX(id), 1) FROM %s));" % (prep.quote(table), prep.quote(table)))
    return out


def schemapy_variant(dialect_name):
    """2a9c9b2 tables, then what 6cd2974's create_all() + upgrade_schema()
    did to them: new tables created, new columns added without FKs."""
    old = load_models('2a9c9b2')
    new = load_models('6cd2974')
    engine = sa.create_mock_engine(f'{dialect_name}://', lambda *a, **k: None)
    dialect = engine.dialect
    prep = dialect.identifier_preparer
    statements = ddl(old, dialect_name)
    columns = {t.name: [c.name for c in t.columns] for t in old.sorted_tables}
    for table in new.sorted_tables:
        if table.name not in old.tables:
            m = sa.MetaData()
            table.to_metadata(m)
            statements += ddl(m, dialect_name)
            columns[table.name] = [c.name for c in table.columns]
            continue
        for c in table.columns:
            if c.name not in old.tables[table.name].c:
                statements.append('ALTER TABLE %s ADD COLUMN %s %s;' % (
                    prep.quote(table.name), prep.quote(c.name), c.type.compile(dialect=dialect)))
                columns[table.name].append(c.name)
        for index in table.indexes:
            statements.append(str(sa.schema.CreateIndex(index).compile(dialect=dialect)).strip() + ';')
    return statements, columns, dialect


def build(variant, dialect_name):
    if variant == '2a9c9b2_schemapy':
        statements, columns, dialect = schemapy_variant(dialect_name)
    else:
        md = load_models(variant)
        statements = ddl(md, dialect_name)
        columns = {t.name: [c.name for c in t.columns] for t in md.sorted_tables}
        dialect = sa.create_mock_engine(f'{dialect_name}://', lambda *a, **k: None).dialect
    header = [f'-- Legacy {variant} database ({dialect_name}), generated by',
              '-- tests/fixtures/generate_legacy_fixtures.py from that commit\'s app/models.py.',
              '-- Do not edit by hand.']
    return '\n'.join(header + statements + inserts(columns, dialect, variant)) + '\n'


VARIANTS = ('f351f40', '2a9c9b2', '2a9c9b2_schemapy', '6cd2974', 'bece0b2', 'ede1f4e')


def main():
    for variant in VARIANTS:
        for dialect_name in DIALECTS:
            path = os.path.join(HERE, f'legacy_{variant}.{dialect_name}.sql')
            with open(path, 'w') as f:
                f.write(build(variant, dialect_name))
            print('wrote', os.path.relpath(path, REPO))


if __name__ == '__main__':
    sys.exit(main())

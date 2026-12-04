"""Alembic migrations (migrations/versions) against fresh and legacy databases.

Legacy databases come from tests/fixtures/legacy_<variant>.<dialect>.sql,
generated once from the old commits' models (see
tests/fixtures/generate_legacy_fixtures.py). Every test runs on SQLite, and
on PostgreSQL too when TEST_POSTGRES_URL points at a server, e.g.

    docker run -d --rm --name sb-pg -e POSTGRES_PASSWORD=pw -p 55432:5432 postgres:16
    TEST_POSTGRES_URL=postgresql://postgres:pw@localhost:55432/postgres \\
        python -m pytest tests/test_migrations.py

(a database is created and dropped per test).
"""
import os
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext

from app import create_app, db
from app.db_upgrade import _alembic_config, current_revision, head_revision, upgrade_database

REPO = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / 'fixtures'
HEAD = '0003_audit_log'
PG_URL = os.environ.get('TEST_POSTGRES_URL')

VARIANTS = ['f351f40', '2a9c9b2', '2a9c9b2_schemapy', '6cd2974', 'bece0b2', 'ede1f4e']
# Before 6cd2974 stored text was HTML-escaped and there was no app_meta
ESCAPED_ERA = {'f351f40', '2a9c9b2'}


# ------------------------------------------------------------------ backends

@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=pytest.mark.skipif(
    not PG_URL, reason='set TEST_POSTGRES_URL to run the PostgreSQL migration tests'))])
def backend(request, tmp_path):
    """Yields a factory: new_database(fixture_variant or None) -> URL."""
    created = []

    if request.param == 'sqlite':
        def new_database(variant=None):
            path = tmp_path / f'{variant or "fresh"}-{uuid.uuid4().hex[:6]}.db'
            con = sqlite3.connect(path)
            if variant:
                con.executescript(_fixture_sql(variant, 'sqlite'))
            con.commit()
            con.close()
            return f'sqlite:///{path}'
        yield new_database
        return

    admin_engine = sa.create_engine(PG_URL, isolation_level='AUTOCOMMIT')

    def new_database(variant=None):
        name = f'sbmig_{uuid.uuid4().hex[:10]}'
        with admin_engine.connect() as conn:
            conn.exec_driver_sql(f'CREATE DATABASE {name}')
        created.append(name)
        url = sa.engine.make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
        if variant:
            engine = sa.create_engine(url)
            with engine.begin() as conn:
                conn.exec_driver_sql(_fixture_sql(variant, 'postgresql'))
            engine.dispose()
        return url

    yield new_database
    with admin_engine.connect() as conn:
        for name in created:
            conn.exec_driver_sql(f'DROP DATABASE IF EXISTS {name} WITH (FORCE)')
    admin_engine.dispose()


def _fixture_sql(variant, dialect):
    return (FIXTURES / f'legacy_{variant}.{dialect}.sql').read_text()


def _app(url, auto_migrate=True):
    class Cfg:
        TESTING = True
        SECRET_KEY = 'test'
        SQLALCHEMY_DATABASE_URI = url
        WTF_CSRF_ENABLED = False
        AUTO_MIGRATE = auto_migrate
    app = create_app(Cfg)
    return app


def _dispose(app):
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _schema_diff():
    with db.engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={'compare_type': True})
        return compare_metadata(ctx, db.metadata)


def _schema_snapshot():
    insp = sa.inspect(db.engine)
    snap = {}
    for t in sorted(insp.get_table_names()):
        snap[t] = (
            [(c['name'], str(c['type']), c['nullable']) for c in insp.get_columns(t)],
            sorted((tuple(f['constrained_columns']), f['referred_table']) for f in insp.get_foreign_keys(t)),
            sorted(tuple(u['column_names']) for u in insp.get_unique_constraints(t)),
            sorted((i['name'], tuple(i['column_names'])) for i in insp.get_indexes(t)),
        )
    return snap


def _counts():
    insp = sa.inspect(db.engine)
    out = {}
    with db.engine.connect() as conn:
        for t in sorted(insp.get_table_names()):
            if t != 'alembic_version':
                out[t] = conn.execute(sa.text(f'SELECT COUNT(*) FROM "{t}"')).scalar()
    return out


def _team_delete_blocked_before_upgrade(url):
    """On the legacy schema, tv_session.winner_team_id -> team blocks
    deleting team 5 (with foreign keys enforced)."""
    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            if engine.dialect.name == 'sqlite':
                conn.exec_driver_sql('PRAGMA foreign_keys=ON')
            try:
                conn.execute(sa.text('DELETE FROM team WHERE id = 5'))
                conn.rollback()
                return False
            except sa.exc.IntegrityError:
                conn.rollback()
                return True
    finally:
        engine.dispose()


# ----------------------------------------------------------- (a) fresh database

def test_fresh_database_upgrades_to_head_and_matches_models(backend):
    url = backend()
    app = _app(url)
    try:
        with app.app_context():
            assert current_revision() == head_revision() == HEAD
            assert _schema_diff() == []
            from app.models import Admin
            assert Admin.query.filter_by(username='admin').count() == 1  # default admin after schema
            assert 'app_meta' not in sa.inspect(db.engine).get_table_names()
            snapshot = _schema_snapshot()
            upgrade_database()  # (c) a second upgrade is a no-op
            assert _schema_snapshot() == snapshot
    finally:
        _dispose(app)

    app2 = _app(url)  # restart: nothing to do, no second admin
    try:
        with app2.app_context():
            from app.models import Admin
            assert Admin.query.count() == 1
            assert current_revision() == HEAD
    finally:
        _dispose(app2)


# --------------------------------------------------------- (b) legacy databases

@pytest.mark.parametrize('variant', VARIANTS)
def test_legacy_database_upgrades_without_losing_data(backend, variant):
    url = backend(variant)
    had_tv_winner = variant in ('f351f40', '2a9c9b2', '2a9c9b2_schemapy', '6cd2974')
    if had_tv_winner:
        assert _team_delete_blocked_before_upgrade(url)

    legacy_engine = sa.create_engine(url)
    legacy_tables = set(sa.inspect(legacy_engine).get_table_names())
    with legacy_engine.connect() as conn:
        before = {t: conn.execute(sa.text(f'SELECT COUNT(*) FROM "{t}"')).scalar() for t in legacy_tables}
    legacy_engine.dispose()

    app = _app(url)  # the startup upgrade
    try:
        with app.app_context():
            assert current_revision() == HEAD
            assert _schema_diff() == []

            # every row kept (app_meta is gone by design; a fresh 'admin'
            # is not created because the database already has admins)
            after = _counts()
            for table, count in before.items():
                if table == 'app_meta':
                    assert table not in after
                else:
                    assert after[table] == count, table
            assert 'audit_log' in after

            tv_cols = {c['name'] for c in sa.inspect(db.engine).get_columns('tv_session')}
            assert tv_cols == {'id', 'code', 'tournament_id', 'created_at', 'last_seen', 'is_active'}

            _check_rows(variant)
            _check_new_writes(variant)

            # deleting a team an old TV row pointed at (foreign keys enforced)
            with db.engine.connect() as conn:
                if db.engine.dialect.name == 'sqlite':
                    conn.exec_driver_sql('PRAGMA foreign_keys=ON')
                    assert conn.exec_driver_sql('PRAGMA foreign_keys').scalar() == 1
                conn.execute(sa.text('DELETE FROM team WHERE id = 5'))
                conn.commit()
            assert db.session.get(_models().Team, 5) is None
            db.session.expire_all()
            assert _models().TVSession.query.filter_by(code='XYZ789').one().tournament_id == 2

            # (c) upgrading again changes nothing - in particular text is not
            # unescaped a second time
            team = db.session.get(_models().Team, 1)
            team.name = 'A &amp; B'
            db.session.commit()
            snapshot, counts = _schema_snapshot(), _counts()
            upgrade_database()
            command.upgrade(_alembic_config(), 'head')
            assert (_schema_snapshot(), _counts()) == (snapshot, counts)
            db.session.expire_all()
            assert db.session.get(_models().Team, 1).name == 'A &amp; B'
    finally:
        _dispose(app)

    app2 = _app(url)  # restart
    try:
        with app2.app_context():
            assert current_revision() == HEAD
            assert db.session.get(_models().Team, 1).name == 'A &amp; B'
            assert _schema_diff() == []
    finally:
        _dispose(app2)


def _models():
    import app.models as m
    return m


def _check_rows(variant):
    m = _models()
    escaped = variant in ESCAPED_ERA
    t1, t2 = db.session.get(m.Tournament, 1), db.session.get(m.Tournament, 2)
    teams = {t.id: t for t in m.Team.query.all()}
    state = db.session.get(m.DisplayState, 1)

    if escaped:  # unescaped exactly once
        assert (t1.name, t2.name) == ('R&D Cup', 'Spring "Open"')
        assert (teams[1].name, teams[1].player1) == ('R&D', 'Al & B')
        assert (teams[2].name, teams[2].player1) == ("O's", "O'Hara")
        assert state.custom_message == 'Fish & Chips'
        if variant == '2a9c9b2':
            assert (t1.description, t1.location) == ('Bots & more', 'Hall "B"')
    else:  # app_meta said done: left alone
        assert (t1.name, t2.name) == ('R&amp;D Cup', 'Spring &quot;Open&quot;')
        assert (teams[1].name, teams[1].player1) == ('R&amp;D', 'Al &amp; B')
        assert teams[2].name == 'O&#x27;s'
        assert state.custom_message == 'Fish &amp; Chips'
        assert (t1.description, t1.location) == ('Bots &amp; more', 'Hall &quot;B&quot;')
    assert teams[3].name == 'Q"Bot"'  # a literal quote was never escaped

    # completed bracket matches read back through the models
    final, m1, m2 = (db.session.get(m.Match, i) for i in (3, 1, 2))
    assert m1.is_completed and m1.winner_id == 1 and m1.next_match_id == 3
    assert (m1.team1_score, m1.team2_score) == (3, 1)
    assert m2.is_completed and m2.winner.name == 'Bolt'
    assert final.is_current and not final.is_completed and final.loser_next_match_id is None
    assert final.tournament.id == 1
    if variant == 'ede1f4e':
        assert m1.completed_at is not None
    else:
        assert m1.completed_at is None
    assert state.mode == 'scoreboard' and state.tournament_id == 1
    # 2a9c9b2's display_state had no winner_team_id (f351f40's did)
    assert state.winner_team_id == (None if variant == '2a9c9b2' else 4)
    assert state.to_dict()['theme'] == 'dark-orange'
    if variant == '2a9c9b2_schemapy':
        # pointed at a team deleted long ago: cleared so the FK could be added
        assert db.session.get(m.DisplayState, 2).winner_team_id is None

    tv = m.TVSession.query.filter_by(code='ABC234').one()
    assert tv.tournament_id == 1 and tv.is_active
    assert tv.to_dict()['tournament_name'] == t1.name

    if variant != 'f351f40':  # no api_token table yet
        token = db.session.get(m.APIToken, 1)
        assert token.name == 'Robot &amp; Co'  # never escaped-on-save, never unescaped
        assert token.get_permissions() == ['score:write', 'match:read']
    assert db.session.get(m.Admin, 1).username == 'admin'


def _check_new_writes(variant):
    """What the current code writes fits the upgraded tables (f351f40 had
    VARCHAR(8) names, VARCHAR(128) password hashes and a global UNIQUE
    team name; Postgres enforces all of that)."""
    m = _models()
    from app import audit
    admin = db.session.get(m.Admin, 1)
    admin.set_password('a-new-password')
    assert len(admin.password_hash) > 128
    db.session.add(m.Team(name='Bolt', player1='Twenty-char player 1'[:30], player2='P2',
                          tournament_id=2))                       # same name, other tournament
    db.session.add(m.Team(name='A' * 20, player1='B' * 30, player2='C' * 30, tournament_id=1))
    match = db.session.get(m.Match, 3)
    match.winner_id, match.is_completed, match.completed_at = 1, True, m.utc_now()
    db.session.add(m.TVSession(code='NEW234', tournament_id=1))
    state = m.DisplayState.for_tournament(2)
    state.start_timer(150)
    audit.record('test.migrated', 'after the upgrade', tournament_id=1, match_id=3)
    db.session.commit()
    assert m.AuditLog.query.filter_by(action='test.migrated').count() == 1
    assert admin.check_password('a-new-password')
    db.session.expire_all()
    assert db.session.get(m.Match, 3).completed_at is not None


def test_unknown_not_null_column_is_relaxed_not_dropped(backend):
    """No model version had a NOT NULL column that was later removed, but a
    hand-added one must not break INSERTs either: 0001 makes it nullable
    and keeps its data."""
    url = backend('2a9c9b2')
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        if engine.dialect.name == 'sqlite':
            create = conn.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE name = 'team'").scalar()
            create = create.replace('CREATE TABLE team', 'CREATE TABLE team_new').replace(
                'PRIMARY KEY (id)', 'legacy_code VARCHAR(5) NOT NULL, PRIMARY KEY (id)')
            conn.exec_driver_sql(create)
            conn.exec_driver_sql("INSERT INTO team_new SELECT *, 'old' FROM team")
            conn.exec_driver_sql('DROP TABLE team')
            conn.exec_driver_sql('ALTER TABLE team_new RENAME TO team')
        else:
            conn.exec_driver_sql("ALTER TABLE team ADD COLUMN legacy_code VARCHAR(5) NOT NULL DEFAULT 'old'")
            conn.exec_driver_sql('ALTER TABLE team ALTER COLUMN legacy_code DROP DEFAULT')
    engine.dispose()

    app = _app(url)
    try:
        with app.app_context():
            col = {c['name']: c for c in sa.inspect(db.engine).get_columns('team')}['legacy_code']
            assert col['nullable']
            with db.engine.connect() as conn:
                assert conn.execute(sa.text('SELECT DISTINCT legacy_code FROM team')).scalars().all() == ['old']
            m = _models()
            db.session.add(m.Team(name='New', player1='a', player2='b', tournament_id=1))
            db.session.commit()
            diff = _schema_diff()
            assert [(d[0], d[3].name) for d in diff] == [('remove_column', 'legacy_code')]
    finally:
        _dispose(app)


# ------------------------------------------------------------------ (d) downgrade

def test_downgrade_is_refused(backend):
    url = backend('2a9c9b2')
    app = _app(url)
    try:
        with app.app_context():
            with pytest.raises(NotImplementedError):
                command.downgrade(_alembic_config(), 'base')
            assert current_revision() == HEAD
    finally:
        _dispose(app)


def test_baseline_downgrade_raises():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        'baseline', REPO / 'migrations' / 'versions' / '0001_baseline.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(NotImplementedError):
        module.downgrade()


# -------------------------------------------------------- startup failures, CLI

def test_failed_upgrade_stops_the_app(backend, caplog):
    """A database Alembic can't upgrade must not get a running app."""
    url = backend('2a9c9b2')
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql('CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)')
        conn.exec_driver_sql("INSERT INTO alembic_version VALUES ('not_a_revision')")
    engine.dispose()
    with pytest.raises(Exception, match='not_a_revision'):
        _app(url)
    assert any('upgrade FAILED' in r.getMessage() for r in caplog.records)


def test_auto_migrate_off_uses_create_all(tmp_path):
    app = _app(f'sqlite:///{tmp_path / "t.db"}', auto_migrate=False)
    try:
        with app.app_context():
            assert 'alembic_version' not in sa.inspect(db.engine).get_table_names()
            assert _schema_diff() == []
    finally:
        _dispose(app)


def _flask(url, *args):
    env = dict(os.environ, DATABASE_URL=url, SECRET_KEY='test', FLASK_DEBUG='0')
    return subprocess.run([sys.executable, '-m', 'flask', '--app', 'run', *args],
                          cwd=REPO, env=env, capture_output=True, text=True, timeout=180)


def test_release_phase_command_upgrades_legacy_database(backend):
    """Procfile release: flask --app run db upgrade"""
    url = backend('2a9c9b2')
    result = _flask(url, 'db', 'upgrade')
    assert result.returncode == 0, result.stderr
    result = _flask(url, 'db', 'current')
    assert result.returncode == 0, result.stderr
    assert f'{HEAD} (head)' in result.stdout
    app = _app(url)  # then the web dyno starts: nothing left to do
    try:
        with app.app_context():
            assert current_revision() == HEAD
            assert _schema_diff() == []
            assert db.session.get(_models().Team, 1).name == 'R&D'
    finally:
        _dispose(app)


@pytest.mark.skipif(not PG_URL, reason='set TEST_POSTGRES_URL')
def test_concurrent_upgrades_are_serialised_on_postgres(backend):
    """Two processes upgrading at once (advisory lock in migrations/env.py)."""
    url = backend('2a9c9b2')
    if not url.startswith('postgresql'):
        pytest.skip('PostgreSQL only')
    env = dict(os.environ, DATABASE_URL=url, SECRET_KEY='test')
    procs = [subprocess.Popen([sys.executable, '-m', 'flask', '--app', 'run', 'db', 'upgrade'],
                              cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(3)]
    for p in procs:
        _, err = p.communicate(timeout=180)
        assert p.returncode == 0, err
    app = _app(url)
    try:
        with app.app_context():
            assert current_revision() == HEAD
            assert _schema_diff() == []
            assert db.session.get(_models().Team, 1).name == 'R&D'  # unescaped once
            assert _models().Team.query.count() == 5
    finally:
        _dispose(app)


# ------------------------------------------- interrupted upgrades, raw '&' text

class _InjectedFailure(Exception):
    pass


def _upgrade_failing_at(monkeypatch, url, fail_at):
    """Start the app with the upgrade failing at `fail_at`: after a revision
    ('0001_baseline', '0002_tv_session_device') or in the middle of 0001
    ('mid-0001': when it records the data migration, after its table
    rebuilds). Expects the app to refuse to start."""
    import app.db_upgrade as db_upgrade
    real_upgrade = db_upgrade.upgrade_database

    def failing_upgrade():
        from flask import current_app
        args = current_app.extensions['migrate'].configure_args
        if fail_at == 'mid-0001':
            def boom(conn, cursor, statement, *a):
                if statement.lstrip().upper().startswith('INSERT INTO APP_META'):
                    raise _InjectedFailure(fail_at)
            sa.event.listen(db.engine, 'before_cursor_execute', boom)
        else:
            def boom(ctx, step, heads, run_args):
                if step.up_revision_id == fail_at:
                    raise _InjectedFailure(fail_at)
            args['on_version_apply'] = [boom]
        try:
            real_upgrade()
        finally:
            args.pop('on_version_apply', None)
            if fail_at == 'mid-0001':
                sa.event.remove(db.engine, 'before_cursor_execute', boom)
            db.engine.dispose()

    monkeypatch.setattr(db_upgrade, 'upgrade_database', failing_upgrade)
    with pytest.raises(Exception) as excinfo:
        _app(url)
    monkeypatch.setattr(db_upgrade, 'upgrade_database', real_upgrade)
    assert isinstance(excinfo.value, _InjectedFailure) or isinstance(
        getattr(excinfo.value, 'orig', None), _InjectedFailure), excinfo.value


def _raw_tables_and_counts(url):
    engine = sa.create_engine(url)
    try:
        insp = sa.inspect(engine)
        tables = sorted(insp.get_table_names())
        with engine.connect() as conn:
            counts = {t: conn.execute(sa.text(f'SELECT COUNT(*) FROM "{t}"')).scalar() for t in tables}
            name = conn.execute(sa.text('SELECT name FROM team WHERE id = 1')).scalar()
        return tables, counts, name
    finally:
        engine.dispose()


@pytest.mark.parametrize('variant', ['f351f40', '2a9c9b2', '6cd2974'])
@pytest.mark.parametrize('fail_at', ['mid-0001', '0001_baseline', '0002_tv_session_device'])
def test_interrupted_upgrade_rolls_back_and_can_be_retried(backend, monkeypatch, variant, fail_at):
    """A failed upgrade leaves the database exactly as it was (SQLite too:
    the whole upgrade is one transaction, batch-mode table copies included),
    so the next start simply runs it again."""
    if fail_at == 'mid-0001' and variant == '6cd2974':
        pytest.skip('6cd2974 already recorded the data migration: 0001 writes nothing there')
    url = backend(variant)
    before = _raw_tables_and_counts(url)

    _upgrade_failing_at(monkeypatch, url, fail_at)

    tables, counts, name = _raw_tables_and_counts(url)
    assert not [t for t in tables if t.startswith('_alembic_tmp_')]
    assert [t for t in tables if t != 'alembic_version'] == before[0]
    if 'alembic_version' in tables:
        assert counts.pop('alembic_version') == 0
    assert (counts, name) == (before[1], before[2])  # rows, and no half-done unescape

    app = _app(url)  # the next start
    try:
        with app.app_context():
            assert current_revision() == HEAD
            assert _schema_diff() == []
            _check_rows(variant)  # unescaped exactly once (or left alone)
    finally:
        _dispose(app)


def test_leftover_batch_copy_from_an_older_failed_upgrade_is_cleaned_up(backend):
    """Databases already left with an empty _alembic_tmp_<table> (by a
    failed SQLite upgrade before upgrades were transactional) recover."""
    url = backend('f351f40')
    if not url.startswith('sqlite'):
        pytest.skip('SQLite only')
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql('CREATE TABLE _alembic_tmp_admin (id INTEGER NOT NULL, PRIMARY KEY (id))')
        conn.exec_driver_sql('CREATE TABLE _alembic_tmp_gone (id INTEGER)')  # not ours to judge
    engine.dispose()
    app = _app(url)
    try:
        with app.app_context():
            assert current_revision() == HEAD
            tables = sa.inspect(db.engine).get_table_names()
            assert '_alembic_tmp_admin' not in tables and '_alembic_tmp_gone' in tables
    finally:
        _dispose(app)


def test_unescape_only_reverses_what_old_versions_escaped(backend):
    """Public registration stored raw text, so 0001 must only undo
    html.escape's own entities (with their semicolon), once: never decode
    'Bots&nothing' (html.unescape: 'Bots¬hing') or '&amp;lt;' twice."""
    url = backend('2a9c9b2')
    raw = {
        10: ('Bots&nothing', 'Team&ltd', 'Sun&times'),
        11: ('Robo&copycat', 'Bot&section', 'R&D'),
        12: ('&amp;lt;b&amp;gt;', 'A &lt;3 &gt; B', '&quot;Q&quot; &#x27;s&#x27;'),
        13: ('A&ampB', '&#38;x', '&nbsp;y'),
        14: ('&#39;t&#39;', '&#34;u&#34;', 'z'),
    }
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        for team_id, (name, p1, p2) in raw.items():
            conn.execute(sa.text('INSERT INTO team (id, name, player1, player2, tournament_id) '
                                 'VALUES (:i, :n, :p1, :p2, 2)'),
                         {'i': team_id, 'n': name, 'p1': p1, 'p2': p2})
    engine.dispose()

    app = _app(url)
    try:
        with app.app_context():
            teams = {t.id: (t.name, t.player1, t.player2) for t in _models().Team.query.all()}
            assert teams[10] == ('Bots&nothing', 'Team&ltd', 'Sun&times')
            assert teams[11] == ('Robo&copycat', 'Bot&section', 'R&D')
            assert teams[12] == ('&lt;b&gt;', 'A <3 > B', '"Q" \'s\'')
            assert teams[13] == ('A&ampB', '&#38;x', '&nbsp;y')
            assert teams[14] == ("'t'", '"u"', 'z')
            assert teams[1][0] == 'R&D'
    finally:
        _dispose(app)


def test_flask_db_commands_do_not_upgrade_or_touch_the_models(tmp_path):
    """`flask db ...` (Flask-Migrate) manages the schema itself: create_app
    must not upgrade first (read-only `db current` stays read-only) or query
    the models (after a model change, `db migrate` would fail on the
    missing column before it could generate the migration)."""
    url = f'sqlite:///{tmp_path / "cli.db"}'
    result = _flask(url, 'db', 'current')
    assert result.returncode == 0, result.stderr
    engine = sa.create_engine(url)
    assert sa.inspect(engine).get_table_names() == []  # nothing created, no admin
    engine.dispose()

    result = _flask(url, '--app', 'run', 'db', 'upgrade')
    assert result.returncode == 0, result.stderr
    assert 'Running upgrade  -> 0001_baseline' in result.stderr  # CLI logging shows each step
    engine = sa.create_engine(url)
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT COUNT(*) FROM admin')).scalar() == 0
        assert conn.execute(sa.text('SELECT version_num FROM alembic_version')).scalar() == HEAD
    engine.dispose()

    app = _app(url)  # the web process: nothing to upgrade, creates the default admin
    try:
        with app.app_context():
            assert _models().Admin.query.count() == 1
    finally:
        _dispose(app)


def test_is_flask_db_command(monkeypatch):
    from app import _is_flask_db_command
    monkeypatch.setenv('FLASK_RUN_FROM_CLI', 'true')
    for argv, expected in [
        (['flask', '--app', 'run', 'db', 'upgrade'], True),
        (['flask', '-A', 'run', '--debug', 'db', 'migrate', '-m', 'x'], True),
        (['flask', '--app=run', '-e', '.env', 'db'], True),
        (['flask', '--app', 'db', 'run'], False),
        (['flask', '--app', 'run', 'run'], False),
        (['flask', 'shell'], False),
    ]:
        monkeypatch.setattr(sys, 'argv', argv)
        assert _is_flask_db_command() is expected, argv
    monkeypatch.setattr(sys, 'argv', ['flask', 'db', 'upgrade'])
    monkeypatch.delenv('FLASK_RUN_FROM_CLI')
    assert _is_flask_db_command() is False  # gunicorn, pytest, python run.py


def test_admin_without_password_gets_admin_password(tmp_path, monkeypatch):
    """f351f40 databases have an admin row with no password hash (it checked
    a hard-coded hash): with ADMIN_PASSWORD set, that admin can log in."""
    path = tmp_path / 'f351.db'
    con = sqlite3.connect(path)
    con.executescript(_fixture_sql('f351f40', 'sqlite'))
    con.execute('UPDATE admin SET password_hash = NULL')
    con.commit()
    con.close()
    monkeypatch.setenv('ADMIN_PASSWORD', 'from-the-env')
    app = _app(f'sqlite:///{path}')
    try:
        with app.app_context():
            admins = {a.username: a for a in _models().Admin.query.all()}
            assert admins['admin'].check_password('from-the-env')
            assert admins['scorer'].password_hash is None  # only one account is unlocked
    finally:
        _dispose(app)


@pytest.mark.skipif(not PG_URL, reason='set TEST_POSTGRES_URL')
def test_blocked_upgrade_times_out_and_leaves_the_database_alone_on_postgres(backend):
    """Another session's open transaction (a forgotten psql BEGIN, a stuck
    request) must not make the release phase wait forever while holding
    locks that stall the live app: it fails after lock_timeout, the schema
    is untouched, and a retry works."""
    import time
    url = backend('2a9c9b2')
    if not url.startswith('postgresql'):
        pytest.skip('PostgreSQL only')
    blocker_engine = sa.create_engine(url)
    blocker = blocker_engine.connect()
    try:
        blocker.execute(sa.text('SELECT COUNT(*) FROM team'))  # holds a lock on team
        started = time.monotonic()
        result = _flask(url, 'db', 'upgrade')
        assert result.returncode != 0
        assert 'lock timeout' in result.stderr
        assert time.monotonic() - started < 120
    finally:
        blocker.rollback()
        blocker.close()
        blocker_engine.dispose()

    tables, counts, name = _raw_tables_and_counts(url)
    assert counts.get('alembic_version', 0) == 0 and name == 'R&amp;D'
    assert 'audit_log' not in tables
    assert _flask(url, 'db', 'upgrade').returncode == 0  # the retry
    assert _raw_tables_and_counts(url)[2] == 'R&D'


def test_database_url_uses_the_installed_postgres_driver(monkeypatch):
    """requirements.txt installs psycopg2; SQLAlchemy 2.1 would default a
    bare postgresql:// URL to psycopg (v3) and fail to import it."""
    from config import get_database_url
    for given, expected in [
        ('postgres://u:p@h:5432/d', 'postgresql+psycopg2://u:p@h:5432/d'),
        ('postgresql://u:p@h/d', 'postgresql+psycopg2://u:p@h/d'),
        ('postgresql+psycopg2://u:p@h/d', 'postgresql+psycopg2://u:p@h/d'),
        ('sqlite:////tmp/x.db', 'sqlite:////tmp/x.db'),
    ]:
        monkeypatch.setenv('DATABASE_URL', given)
        assert get_database_url() == expected

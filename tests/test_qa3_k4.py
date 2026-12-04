"""QA round 3, group K4: infrastructure, offline assets, health and docs.

- F3.0: every page works on a venue network without internet: Bootstrap,
  its icons, the socket.io client and jsQR are served from app/static/vendor.
- F5.0: on PostgreSQL every database wait is bounded (connect, query, lock,
  pool), so one stalled query can't freeze the single gevent worker for long.
- f5.0: on Heroku the web process retries the database for a while at boot.
- F1.3: changing your own password with Health open keeps this browser's iPad.
- f5.1: Health during a database outage doesn't say "No tournament is
  running" or "showing a deleted tournament".
- f2.3: score taps don't fill Health's "Recent changes".
- f0.3: Health says "Stopped" for a match with points and no clock.
- f3.6: a development server bound to 127.0.0.1 is called out as such.
- f5.4 / f3.2 / f3.4 / f3.5: admin password hints and checks.
- f5.5: the Procfile closes old websockets quickly on a restart.
"""
import importlib
import json
import logging
import pathlib
import re
import shutil
import subprocess

import pytest
from werkzeug.security import generate_password_hash

import config
from app import (_connect_with_retry, create_app, db, presence, set_password_command, socketio)
from app import health
from app.models import Admin, AuditLog, Match, Team, Tournament, TVSession, utc_now
from app.brackets import generate_bracket

ROOT = pathlib.Path(__file__).resolve().parent.parent
VENDOR = ROOT / 'app' / 'static' / 'vendor'
TEMPLATES = ROOT / 'app' / 'templates'
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
PAGE_CONFIG_RE = re.compile(r'<script id="page-config" type="application/json">(.*?)</script>', re.S)
# A script, stylesheet, font or image loaded from another host
EXTERNAL_RE = re.compile(r'''<(?:script|link|img|iframe|source)\b[^>]*\b(?:src|href)\s*=\s*["']\s*(?:https?:)?//''',
                         re.I)

auth_module = importlib.import_module('app.blueprints.auth')


def _cfg(url, **extra):
    attrs = dict(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI=url,
                 WTF_CSRF_ENABLED=False, AUTO_MIGRATE=False)
    attrs.update(extra)
    return type('Cfg', (), attrs)


def _dispose(app):
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _tournament(name='Arena', teams=4):
    t = Tournament(name=name, format='single_elimination', registration_code=None)
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(teams):
        team = Team(name=f'{name[:12]} {i}', player1='a', player2='b', tournament_id=t.id)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    generate_bracket(t.id, 'single_elimination', ids)
    t.status = 'in_progress'
    db.session.commit()
    return t.id


def _health(client):
    r = client.get('/api/health')
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def _run_health_js(tmp_path, response):
    scenario = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    scenario.write_text(json.dumps({
        'pageConfig': {'apiUrl': '/api/health', 'auditUrl': '/admin/audit',
                       'tournamentUrlPrefix': '/admin/tournaments/', 'pollMs': 3000},
        'responses': {'/api/health': response},
        'steps': [],
    }))
    result = subprocess.run([NODE, str(HARNESS), str(ROOT / 'app' / 'static' / 'js' / 'health.js'),
                             str(scenario)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


# ------------------------------------------------------------ F3.0 offline assets

VENDORED = [
    'vendor/bootstrap/bootstrap.min.css',
    'vendor/bootstrap/bootstrap.bundle.min.js',
    'vendor/bootstrap-icons/bootstrap-icons.css',
    'vendor/bootstrap-icons/fonts/bootstrap-icons.woff2',
    'vendor/bootstrap-icons/fonts/bootstrap-icons.woff',
    'vendor/socket.io/socket.io.min.js',
    'vendor/jsqr/jsQR.min.js',
]


class TestOfflineAssets:
    def test_no_template_loads_anything_from_another_host(self):
        offenders = []
        for path in TEMPLATES.rglob('*.html'):
            for n, line in enumerate(path.read_text().splitlines(), 1):
                if EXTERNAL_RE.search(line) or re.search(r'url\(\s*["\']?https?://', line):
                    offenders.append(f'{path.relative_to(ROOT)}:{n}: {line.strip()}')
        assert offenders == []

    def test_static_css_and_js_load_nothing_from_another_host(self):
        offenders = []
        for path in (ROOT / 'app' / 'static').rglob('*'):
            if path.suffix not in ('.css', '.js'):
                continue
            text = path.read_text(errors='replace')
            if re.search(r'url\(\s*["\']?(?:https?:)?//', text) or re.search(r'@import\s+["\']?(?:https?:)?//', text):
                offenders.append(str(path.relative_to(ROOT)))
            if 'sourceMappingURL' in text:
                offenders.append(f'{path.relative_to(ROOT)} (sourceMappingURL)')
        assert offenders == []

    def test_vendored_files_exist_and_are_recorded(self):
        readme = (VENDOR / 'README.md').read_text()
        for name in VENDORED:
            path = ROOT / 'app' / 'static' / name
            assert path.is_file() and path.stat().st_size > 1000, name
        for version in ('Bootstrap 5.3.2', 'Bootstrap Icons 1.11.1', 'Socket.IO client 4.7.2', 'jsQR 1.4.0'):
            assert version in readme
        assert (VENDOR / 'socket.io' / 'socket.io.min.js').read_text().startswith('/*!\n * Socket.IO v4.7.2')
        assert 'v5.3.2' in (VENDOR / 'bootstrap' / 'bootstrap.min.css').read_text()[:200]

    def test_icon_font_is_next_to_its_css(self):
        css = (VENDOR / 'bootstrap-icons' / 'bootstrap-icons.css').read_text()
        urls = re.findall(r'url\("\./([^"?]+)', css)
        assert urls and all((VENDOR / 'bootstrap-icons' / u).is_file() for u in urls)

    def test_pages_reference_the_vendored_files_and_they_are_served(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Offline Cup')
        pages = ['/', '/login', '/display/', f'/display/live/{tid}', f'/display/bracket/{tid}',
                 '/register/', '/admin/', '/admin/health', f'/input/tournament/{tid}/ipad', '/input/']
        for path in pages:
            r = authenticated_client.get(path)
            assert r.status_code == 200, path
            html = r.get_data(as_text=True)
            assert not EXTERNAL_RE.search(html), path
            assert '/static/vendor/bootstrap/bootstrap.min.css?v=' in html, path
            assert '/static/vendor/socket.io/socket.io.min.js?v=' in html, path
            assert '/static/vendor/bootstrap/bootstrap.bundle.min.js?v=' in html, path
            assert '/static/vendor/bootstrap-icons/bootstrap-icons.css?v=' in html, path
        assert '/static/vendor/jsqr/jsQR.min.js?v=' in authenticated_client.get('/input/').get_data(as_text=True)
        for name in VENDORED:
            r = authenticated_client.get('/static/' + name)
            assert r.status_code == 200 and len(r.data) > 1000, name
            r.close()


# ------------------------------------------------------------ F5.0 PostgreSQL time limits

class TestPostgresTimeLimits:
    def test_postgres_gets_bounded_waits(self):
        options = config.engine_options_for('postgresql+psycopg2://u:p@db.example:5432/x',
                                            {'pool_pre_ping': True})
        assert options['pool_pre_ping'] is True
        assert options['pool_timeout'] == 10
        args = options['connect_args']
        assert args['connect_timeout'] == 5
        assert args['keepalives'] == 1 and args['keepalives_idle'] == 10
        assert args['tcp_user_timeout'] == 15000
        # Server-side limits are a SET on connect, not a startup parameter (PgBouncer)
        assert 'options' not in args
        assert "statement_timeout = '10s'" in config.POSTGRES_SESSION_SQL
        assert "lock_timeout = '3s'" in config.POSTGRES_SESSION_SQL

    def test_explicit_settings_win(self):
        options = config.engine_options_for('postgresql+psycopg2://x', {
            'pool_timeout': 3, 'connect_args': {'connect_timeout': 2}})
        assert options['pool_timeout'] == 3
        assert options['connect_args']['connect_timeout'] == 2
        assert options['connect_args']['keepalives'] == 1

    def test_sqlite_is_unchanged(self):
        assert config.engine_options_for('sqlite:///x.db', {'pool_pre_ping': True}) == {'pool_pre_ping': True}
        assert config.engine_options_for('sqlite://', None) == {}

    def test_create_app_applies_them_only_to_postgres(self, tmp_path):
        app = create_app(_cfg(f'sqlite:///{tmp_path / "a.db"}',
                              SQLALCHEMY_ENGINE_OPTIONS={'pool_pre_ping': True}))
        try:
            assert app.config['SQLALCHEMY_ENGINE_OPTIONS'] == {'pool_pre_ping': True}
        finally:
            _dispose(app)

    def test_no_psycogreen(self):
        """Deliberately not psycogreen: the app relies on gevent not switching
        greenlets in the middle of database work (as with SQLite)."""
        assert 'psycogreen' not in (ROOT / 'requirements.txt').read_text()


class TestBootRetry:
    def test_heroku_retries_until_the_database_answers(self, monkeypatch, caplog):
        import app as app_module
        monkeypatch.setenv('DYNO', 'web.1')
        monkeypatch.setattr(app_module.time, 'sleep', lambda s: None)
        calls = []

        def check():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError('connection refused')
            return 'ok'

        caplog.set_level(logging.WARNING, logger='app')
        assert _connect_with_retry(check) == 'ok'
        assert len(calls) == 3
        assert sum('Cannot connect to the database yet' in r.getMessage() for r in caplog.records) == 2

    def test_heroku_gives_up_after_the_retry_window(self, monkeypatch):
        import app as app_module
        monkeypatch.setenv('DYNO', 'web.1')
        clock = [0.0]
        monkeypatch.setattr(app_module.time, 'monotonic', lambda: clock[0])

        def sleep(s):
            clock[0] += s
        monkeypatch.setattr(app_module.time, 'sleep', sleep)
        calls = []

        def check():
            calls.append(1)
            raise RuntimeError('down')

        with pytest.raises(RuntimeError):
            _connect_with_retry(check)
        assert 5 <= len(calls) <= app_module.BOOT_DB_RETRY_S // app_module.BOOT_DB_RETRY_PAUSE_S + 1
        assert clock[0] < app_module.BOOT_DB_RETRY_S

    def test_elsewhere_one_try(self, monkeypatch):
        monkeypatch.delenv('DYNO', raising=False)
        calls = []

        def check():
            calls.append(1)
            raise RuntimeError('down')

        with pytest.raises(RuntimeError):
            _connect_with_retry(check)
        assert calls == [1]


# ------------------------------------------------------------ F1.3 own password + Health

def _add_admin(app, username, password='password123'):
    with app.app_context():
        user = Admin(username=username)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        return user.id


def _login(app, username, password='password123', ip='10.0.0.1'):
    client = app.test_client()
    client.environ_base['REMOTE_ADDR'] = ip
    r = client.post('/login', data={'username': username, 'password': password})
    assert r.status_code == 302, r.data[:300]
    return client


class TestOwnPasswordChangeWithHealthOpen:
    def test_health_keeps_this_browsers_ipad_and_ends_the_others(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Pw Cup')
        uid = _add_admin(app, 'boss')
        browser = _login(app, 'boss')
        ipad = socketio.test_client(app, flask_test_client=browser)
        ipad.emit('join_tournament', {'tournament_id': tid, 'page': 'ipad'})
        other = socketio.test_client(app, flask_test_client=_login(app, 'boss', ip='10.0.0.2'))
        other.emit('join_tournament', {'tournament_id': tid, 'page': 'ipad'})
        ipad.get_received()
        other.get_received()

        assert browser.post(f'/admin/users/{uid}/change-password',
                            data={'password': 'changed-pass'}).status_code == 302
        # Health polls (another admin's page) after the change
        data = _health(authenticated_client)
        _health(browser)  # and this browser's own Health tab

        assert 'auth_required' not in [m['name'] for m in ipad.get_received()]
        assert 'auth_required' in [m['name'] for m in other.get_received()]
        card = next(t for t in data['tournaments'] if t['id'] == tid)
        assert card['controllers'] == 1
        ack = ipad.emit('refresh_display', {}, callback=True)
        assert not (isinstance(ack, dict) and ack.get('ok') is False)
        ipad.disconnect()
        other.disconnect()

    def test_rebind_touches_only_that_login(self):
        presence.reset()
        presence._connections['a'] = {'sid': 'a', 'kind': 'controller', 'base_kind': 'controller',
                                      'login_id': 'L1', 'admin_fp': 'old'}
        presence._connections['b'] = {'sid': 'b', 'kind': 'controller', 'base_kind': 'controller',
                                      'login_id': 'L2', 'admin_fp': 'old'}
        presence._connections['c'] = {'sid': 'c', 'kind': 'viewer', 'base_kind': 'viewer',
                                      'login_id': None, 'admin_fp': None}
        try:
            assert presence.rebind('L1', 'new') == ['a']
            assert presence._connections['a']['admin_fp'] == 'new'
            assert presence._connections['b']['admin_fp'] == 'old'
            assert presence.rebind(None, 'new') == [] and presence.rebind('L1', None) == []
        finally:
            presence.reset()


# ------------------------------------------------------------ Health

class TestHealthDuringOutage:
    def test_no_running_or_deleted_claims_without_the_database(self, app, authenticated_client,
                                                               monkeypatch):
        with app.app_context():
            tid = _tournament('Outage Cup')
        # A TV following that tournament
        tv = app.test_client()
        html = tv.get(f'/display/live/{tid}').get_data(as_text=True)
        code = json.loads(PAGE_CONFIG_RE.search(html).group(1))['tvCode']
        sio = socketio.test_client(app, flask_test_client=tv)
        sio.emit('join_tv', {'code': code})
        sio.emit('join_tournament', {'tournament_id': tid})
        assert _health(authenticated_client)['tournaments_unavailable'] is False

        monkeypatch.setattr(health, 'db_check', lambda: (False, None))
        data = _health(authenticated_client)
        assert data['tournaments_unavailable'] is True
        assert data['other_tvs'] == []
        assert 'Database check failed' in data['warnings']
        assert any("can't reach its database" in n and 'Do NOT restore a backup' in n
                   for n in data['notes'])
        sio.disconnect()

    @needs_node
    def test_page_says_unavailable(self, tmp_path):
        data = {'status': 'red', 'warnings': ['Database check failed'], 'notes': [],
                'server': {'db_ok': False, 'realtime_ok': True, 'async_mode': 'gevent'},
                'tournaments': [], 'tournaments_unavailable': True, 'unassigned_tvs': [],
                'other_tvs': [], 'recent_audit': []}
        texts = [e['text'] for e in _run_health_js(tmp_path, data)['created']]
        assert 'Tournament status unavailable: the database is unreachable.' in texts
        assert 'No tournament is running.' not in texts
        assert 'Nothing recorded yet.' not in texts
        assert not any('deleted tournament' in t for t in texts)

    @needs_node
    def test_page_unchanged_when_the_database_is_fine(self, tmp_path):
        data = {'status': 'green', 'warnings': [], 'notes': [],
                'server': {'db_ok': True, 'realtime_ok': True, 'async_mode': 'gevent'},
                'tournaments': [], 'tournaments_unavailable': False, 'unassigned_tvs': [],
                'other_tvs': [], 'recent_audit': []}
        texts = [e['text'] for e in _run_health_js(tmp_path, data)['created']]
        assert 'No tournament is running.' in texts and 'Nothing recorded yet.' in texts


class TestHealthDetails:
    def test_recent_changes_skip_score_taps(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Taps')
            db.session.add(AuditLog(actor='admin', action='display.mode', tournament_id=tid,
                                    summary='Screens: Scoreboard'))
            for i in range(20):
                db.session.add(AuditLog(actor='admin', action='match.score', tournament_id=tid,
                                        summary=f'Score {i}'))
            db.session.commit()
        rows = _health(authenticated_client)['recent_audit']
        assert rows and all(r['action'] != 'match.score' for r in rows)
        assert rows[0]['summary'] == 'Screens: Scoreboard'

    @needs_node
    def test_clock_stopped_when_points_but_no_clock(self, tmp_path):
        def card(t1, t2):
            return {'id': 1, 'name': 'Cup', 'status': 'green', 'phase': 'running',
                    'current_match': {'id': 5, 'team1': {'id': 1, 'name': 'A'}, 'team2': {'id': 2, 'name': 'B'},
                                      'team1_score': t1, 'team2_score': t2},
                    'display': {'mode': 'scoreboard'}, 'clock': None, 'monitors': [], 'controllers': 1,
                    'warnings': [], 'notes': []}
        base = {'status': 'green', 'warnings': [], 'notes': [], 'server': {'db_ok': True},
                'unassigned_tvs': [], 'other_tvs': [], 'recent_audit': []}
        texts = [e['text'] for e in _run_health_js(tmp_path, {**base, 'tournaments': [card(2, 1)]})['created']]
        assert 'Stopped' in texts and 'Not started' not in texts
        texts = [e['text'] for e in _run_health_js(tmp_path, {**base, 'tournaments': [card(0, 0)]})['created']]
        assert 'Not started' in texts

    def test_dev_server_on_loopback_says_restart_with_host(self, app, monkeypatch):
        monkeypatch.setattr(health, 'lan_address', lambda: '192.168.1.20')
        werkzeug = {'SERVER_SOFTWARE': 'Werkzeug/3.0.1 Python/3.11.9'}
        with app.test_request_context('/', base_url='http://localhost:5001', environ_base=werkzeug):
            # flask run without --host: Werkzeug's SERVER_NAME is the bound address
            from flask import request
            request.environ['SERVER_NAME'] = '127.0.0.1'
            note = health.local_address_note()
            assert note.startswith('This server only listens on this computer')
            assert '--host 0.0.0.0' in note and '192.168.1.20' not in note
            request.environ['SERVER_NAME'] = '0.0.0.0'
            assert 'http://192.168.1.20:5001' in health.local_address_note()
        # gunicorn: SERVER_NAME is not the bound address, so the LAN note stays
        with app.test_request_context('/', base_url='http://localhost:5001'):
            assert 'http://192.168.1.20:5001' in health.local_address_note()


# ------------------------------------------------------------ admin password hints

class TestAdminPasswordHints:
    def test_heroku_hint_uses_heroku_run(self, monkeypatch):
        monkeypatch.delenv('DYNO', raising=False)
        assert set_password_command('admin') == 'flask --app run set-admin-password admin'
        monkeypatch.setenv('DYNO', 'web.1')
        assert set_password_command('admin') == 'heroku run "flask --app run set-admin-password admin"'

    def test_restart_with_the_same_admin_password_is_quiet(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv('ADMIN_PASSWORD', 'same-pass-123')
        path = tmp_path / 'a.db'
        _dispose(create_app(_cfg(f'sqlite:///{path}')))
        caplog.clear()
        caplog.set_level(logging.WARNING, logger='app')
        _dispose(create_app(_cfg(f'sqlite:///{path}')))
        assert not any('NOT used' in r.getMessage() for r in caplog.records)

    def test_a_different_admin_password_still_warns_with_the_users_menu(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv('DYNO', 'web.1')
        monkeypatch.setenv('ALLOW_EPHEMERAL_SQLITE', '1')
        monkeypatch.setenv('ADMIN_PASSWORD', 'first-pass-1')
        path = tmp_path / 'a.db'
        _dispose(create_app(_cfg(f'sqlite:///{path}')))
        monkeypatch.setenv('ADMIN_PASSWORD', 'other-pass-2')
        caplog.set_level(logging.WARNING, logger='app')
        _dispose(create_app(_cfg(f'sqlite:///{path}')))
        notes = [r.getMessage() for r in caplog.records if 'NOT used' in r.getMessage()]
        assert notes and 'Manage Users' in notes[0]
        assert 'heroku run "flask --app run set-admin-password admin"' in notes[0]

    def test_short_admin_password_is_not_used(self, tmp_path, monkeypatch, caplog):
        monkeypatch.delenv('DYNO', raising=False)
        monkeypatch.setenv('ADMIN_PASSWORD', 'abc')
        caplog.set_level(logging.WARNING, logger='app')
        app = create_app(_cfg(f'sqlite:///{tmp_path / "a.db"}'))
        try:
            messages = ' '.join(r.getMessage() for r in caplog.records)
            assert 'ADMIN_PASSWORD is too short' in messages
            assert 'ADMIN_PASSWORD was too short, so a random password was made' in messages
            assert 'Manage Users' in messages
            with app.app_context():
                assert not Admin.query.filter_by(username='admin').one().check_password('abc')
        finally:
            _dispose(app)

    def test_cli_names_the_database_and_checks_length_first(self, tmp_path, monkeypatch):
        monkeypatch.delenv('DYNO', raising=False)
        monkeypatch.delenv('DATABASE_URL', raising=False)
        monkeypatch.delenv('ADMIN_PASSWORD', raising=False)
        path = tmp_path / 'cli.db'
        app = create_app(_cfg(f'sqlite:///{path}'))
        try:
            runner = app.test_cli_runner()
            result = runner.invoke(args=['set-admin-password', 'carol'],
                                   input='short\nlong-enough-1\nlong-enough-1\n')
            assert result.exit_code == 0, result.output
            assert 'at least 8 characters' in result.output
            assert f'in the database sqlite {path}' in result.output
            assert 'heroku run "flask --app run set-admin-password carol"' in result.output
            with app.app_context():
                assert Admin.query.filter_by(username='carol').one().check_password('long-enough-1')
        finally:
            _dispose(app)

    def test_database_label_never_shows_the_password(self):
        from sqlalchemy import create_engine
        from app import _database_label
        engine = create_engine('postgresql+psycopg2://user:s3cret@ec2-1-2.aws.com:5432/d8abc')
        label = _database_label(engine)
        assert label == 'postgresql ec2-1-2.aws.com:5432/d8abc' and 's3cret' not in label


# ------------------------------------------------------------ Procfile and docs

class TestProcfileAndDocs:
    def test_procfile_closes_old_websockets_quickly(self):
        web = next(line for line in (ROOT / 'Procfile').read_text().splitlines() if line.startswith('web:'))
        assert '--graceful-timeout 5' in web and '-w 1' in web
        assert web[len('web:'):].strip() == health.GUNICORN_COMMAND

    def test_readme(self):
        readme = (ROOT / 'README.md').read_text()
        assert 'No internet connection is needed' in readme
        assert 'deadlines' not in readme
        assert 'Admin → Users' not in readme and 'Admin -> Users' not in readme
        assert 'Manage Users' in readme
        assert 'Health shows Database **FAILED**' in readme
        assert 'Do **not** restore a backup' in readme

"""QA round 2, group H4a: accounts, auth and config.

- R6.1: while the database is unreachable, /api/health still answers a
  signed-in admin (so Health can say "Database check failed" in red), no
  device is logged out by the outage, and a page loaded during it (a TV that
  was reloaded) gets a 503 page that retries by itself instead of a bare 500.
- r6.0: pooled connections are pinged before use (Postgres restart).
- r6.2: the Heroku-without-Postgres refusal doesn't say "No DATABASE_URL"
  when DATABASE_URL is set to SQLite.
- R6.2: an ADMIN_PASSWORD that is not used is logged as a WARNING.
- r3.1: changing your own password keeps the sockets this browser has open
  (the iPad tab next to the Users tab); other devices are still logged out.
"""
import importlib
import logging
import sqlite3
from contextlib import contextmanager

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from werkzeug.security import generate_password_hash

from app import EPHEMERAL_SQLITE_MESSAGE, create_app, db, socketio
from app.models import Admin, Tournament

auth_module = importlib.import_module('app.blueprints.auth')

FETCH = {'Sec-Fetch-Mode': 'cors'}
NAVIGATE = {'Sec-Fetch-Mode': 'navigate', 'Accept': 'text/html,application/xhtml+xml,*/*;q=0.8'}


def _cfg(url, **extra):
    attrs = dict(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI=url,
                 WTF_CSRF_ENABLED=False, AUTO_MIGRATE=False)
    attrs.update(extra)
    return type('Cfg', (), attrs)


def _dispose(app):
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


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


def _accepted(ack):
    return not (isinstance(ack, dict) and ack.get('ok') is False)


# ------------------------------------------------------------ database outage (R6.1)

@pytest.fixture
def file_app(tmp_path, monkeypatch):
    """An app on a SQLite file (its own connection pool, like production)."""
    monkeypatch.delenv('ADMIN_PASSWORD', raising=False)
    app = create_app(_cfg(f'sqlite:///{tmp_path / "outage.db"}'))
    with app.app_context():
        db.session.add(Tournament(name='Outage Cup', format='single_elimination'))
        db.session.commit()
    yield app
    _dispose(app)


@contextmanager
def database_down(app):
    """Every statement fails with the driver's OperationalError, as it does
    when Postgres is down or restarting (even SELECT 1)."""
    def refuse(conn, cursor, statement, parameters, *args):
        raise OperationalError(statement, parameters,
                               sqlite3.OperationalError('server closed the connection unexpectedly'))
    with app.app_context():
        db.session.remove()
        engine = db.engine
    event.listen(engine, 'before_cursor_execute', refuse)
    try:
        yield
    finally:
        event.remove(engine, 'before_cursor_execute', refuse)


class TestDatabaseOutage:
    def test_health_reports_the_database_failure_instead_of_a_500(self, file_app):
        _add_admin(file_app, 'op')
        client = _login(file_app, 'op')
        assert client.get('/api/health').get_json()['server']['db_ok'] is True
        with database_down(file_app):
            r = client.get('/api/health')
            assert r.status_code == 200, r.data[:300]
            data = r.get_json()
            assert data['server']['db_ok'] is False
            assert 'Database check failed' in data['warnings']
            assert data['status'] == 'red'
        # Nobody was logged out by the outage
        r = client.get('/api/health')
        assert r.status_code == 200 and r.get_json()['server']['db_ok'] is True
        assert client.get('/admin/').status_code == 200

    def test_health_still_needs_a_login_during_the_outage(self, file_app):
        with database_down(file_app):
            r = file_app.test_client().get('/api/health')
            assert r.status_code == 401 and r.get_json()['code'] == 'auth'

    def test_a_logged_out_session_is_not_let_in_by_the_outage(self, file_app):
        _add_admin(file_app, 'op')
        client = _login(file_app, 'op')
        copy = file_app.test_client()
        with client.session_transaction() as s:
            saved = dict(s)
        with copy.session_transaction() as s:
            s.update(saved)
        client.get('/logout')  # revokes the copy's login id too
        with database_down(file_app):
            assert copy.get('/api/health').status_code != 200

    def test_other_admin_calls_get_a_503_not_a_logout(self, file_app):
        _add_admin(file_app, 'op')
        client = _login(file_app, 'op')
        with database_down(file_app):
            r = client.get('/api/tournament/1/last-result')
            assert r.status_code == 503
            assert r.get_json()['code'] == 'db_unavailable'
            r = client.get('/admin/', headers=NAVIGATE)
            assert r.status_code == 503
            html = r.get_data(as_text=True)
            assert 'http-equiv="refresh"' in html and 'database' in html
        with client.session_transaction() as s:
            assert s.get('admin_id')  # the cookie was left alone
        assert client.get('/admin/').status_code == 200

    def test_a_tv_reloaded_during_the_outage_retries_by_itself(self, file_app):
        tv = file_app.test_client()
        assert tv.get('/display/live/1').status_code == 200
        with database_down(file_app):
            r = tv.get('/display/live/1', headers=NAVIGATE)
            assert r.status_code == 503
            assert r.headers['Retry-After'] == '5'
            assert r.headers['Cache-Control'] == 'no-store'
            html = r.get_data(as_text=True)
            assert '<meta http-equiv="refresh" content="5">' in html
            assert 'Reconnecting' in html
        assert tv.get('/display/live/1').status_code == 200

    def test_a_form_post_during_the_outage_says_it_may_not_be_saved(self, file_app):
        _add_admin(file_app, 'op')
        client = _login(file_app, 'op')
        with database_down(file_app):
            r = client.post('/admin/users/add', data={'username': 'x', 'password': 'y' * 8})
            assert r.status_code == 503
            html = r.get_data(as_text=True)
            assert 'may not have been saved' in html
            assert 'http-equiv="refresh"' not in html  # never re-sent by itself

    def test_the_token_api_answers_json_during_the_outage(self, file_app):
        # A script or overlay (Accept: */*, no fetch headers) needs JSON, not a page
        r = file_app.test_client().get('/ext/v1/tournament/1', headers={
            'Authorization': 'Bearer some-token', 'Accept': '*/*'})
        assert r.status_code == 401  # database up: the bogus token is refused
        with database_down(file_app):
            r = file_app.test_client().get('/ext/v1/tournament/1', headers={
                'Authorization': 'Bearer some-token', 'Accept': '*/*'})
            assert r.status_code == 503
            assert r.get_json()['code'] == 'db_unavailable'

    def test_an_admin_socket_survives_the_outage(self, file_app):
        _add_admin(file_app, 'ipad')
        client = _login(file_app, 'ipad')
        with database_down(file_app):
            sio = socketio.test_client(file_app, flask_test_client=client)
            assert sio.is_connected()
            assert 'auth_required' not in [m['name'] for m in sio.get_received()]
        assert _accepted(sio.emit('refresh_display', {}, callback=True))
        sio.disconnect()


class TestServerErrorPages:
    @pytest.fixture
    def crashing_app(self, app):
        app.config['PROPAGATE_EXCEPTIONS'] = False
        for endpoint in ('display.display_live', 'admin.manage_users'):
            def boom(*args, **kwargs):
                raise RuntimeError('bug')
            app.view_functions[endpoint] = boom
        return app

    def test_a_crash_on_a_tv_page_retries_by_itself(self, crashing_app, client):
        r = client.get('/display/live/1', headers=NAVIGATE)
        assert r.status_code == 500
        assert '<meta http-equiv="refresh" content="5">' in r.get_data(as_text=True)

    def test_a_crash_on_an_admin_page_does_not_loop(self, crashing_app, authenticated_client):
        r = authenticated_client.get('/admin/users', headers=NAVIGATE)
        assert r.status_code == 500
        html = r.get_data(as_text=True)
        assert 'Something went wrong' in html and 'http-equiv="refresh"' not in html

    def test_a_fetch_gets_json(self, crashing_app, client):
        r = client.get('/display/live/1', headers=FETCH)
        assert r.status_code == 500
        assert r.get_json()['code'] == 'server_error'


# ------------------------------------------------------------ config (r6.0, r6.2, R6.2)

class TestConfig:
    def test_pooled_connections_are_pinged_before_use(self):
        from config import Config
        assert Config.SQLALCHEMY_ENGINE_OPTIONS['pool_pre_ping'] is True

    def test_engine_gets_pre_ping(self, tmp_path):
        from config import Config
        app = create_app(_cfg(f'sqlite:///{tmp_path / "x.db"}',
                              SQLALCHEMY_ENGINE_OPTIONS=Config.SQLALCHEMY_ENGINE_OPTIONS))
        try:
            with app.app_context():
                assert db.engine.pool._pre_ping is True
        finally:
            _dispose(app)

    def test_sqlite_database_url_on_heroku_is_not_called_missing(self, tmp_path, monkeypatch):
        url = f'sqlite:///{tmp_path / "x.db"}'
        monkeypatch.setenv('DYNO', 'release.3')
        monkeypatch.setenv('DATABASE_URL', url)
        monkeypatch.delenv('ALLOW_EPHEMERAL_SQLITE', raising=False)
        with pytest.raises(RuntimeError) as err:
            create_app(_cfg(url))
        message = str(err.value)
        assert 'No DATABASE_URL' not in message
        assert 'DATABASE_URL points to SQLite' in message
        assert 'heroku addons:create heroku-postgresql' in message
        assert 'ALLOW_EPHEMERAL_SQLITE=1' in message

    def test_missing_database_url_keeps_its_message(self, tmp_path, monkeypatch):
        monkeypatch.setenv('DYNO', 'web.1')
        monkeypatch.delenv('DATABASE_URL', raising=False)
        monkeypatch.delenv('ALLOW_EPHEMERAL_SQLITE', raising=False)
        with pytest.raises(RuntimeError) as err:
            create_app(_cfg(f'sqlite:///{tmp_path / "x.db"}'))
        assert str(err.value) == EPHEMERAL_SQLITE_MESSAGE

    def test_unused_admin_password_is_a_warning(self, tmp_path, monkeypatch, caplog):
        path = tmp_path / 'app.db'
        monkeypatch.delenv('ADMIN_PASSWORD', raising=False)
        app = create_app(_cfg(f'sqlite:///{path}'))
        with app.app_context():
            Admin.query.filter_by(username='admin').one().password_hash = \
                generate_password_hash('old-pass-456')
            db.session.commit()
        _dispose(app)

        monkeypatch.setenv('ADMIN_PASSWORD', 'new-strong-pw-1')
        caplog.set_level(logging.WARNING, logger='app')
        app = create_app(_cfg(f'sqlite:///{path}'))
        try:
            notes = [r for r in caplog.records if 'ADMIN_PASSWORD is set but NOT used' in r.getMessage()]
            assert notes and notes[0].levelno == logging.WARNING
            assert 'set-admin-password admin' in notes[0].getMessage()
            _login(app, 'admin', 'old-pass-456')  # the existing password still works
        finally:
            _dispose(app)


# ------------------------------------------------------------ own password change (r3.1)

class TestOwnPasswordChangeKeepsThisBrowsersSockets:
    def test_ipad_tab_in_the_same_browser_keeps_working(self, app):
        uid = _add_admin(app, 'boss')
        browser = _login(app, 'boss')
        ipad_tab = socketio.test_client(app, flask_test_client=browser)
        assert _accepted(ipad_tab.emit('refresh_display', {}, callback=True))

        r = browser.post(f'/admin/users/{uid}/change-password', data={'password': 'changed-pass'})
        assert r.status_code == 302

        assert _accepted(ipad_tab.emit('refresh_display', {}, callback=True))
        assert 'auth_required' not in [m['name'] for m in ipad_tab.get_received()]
        # A new tab of this browser uses the refreshed cookie
        new_tab = socketio.test_client(app, flask_test_client=browser)
        assert _accepted(new_tab.emit('refresh_display', {}, callback=True))
        ipad_tab.disconnect()
        new_tab.disconnect()

    def test_other_devices_and_cookie_copies_are_still_logged_out(self, app):
        uid = _add_admin(app, 'boss')
        browser = _login(app, 'boss')
        other_ipad = socketio.test_client(app, flask_test_client=_login(app, 'boss', ip='10.0.0.2'))
        stolen = app.test_client()
        with browser.session_transaction() as s:
            saved = dict(s)
        with stolen.session_transaction() as s:
            s.update(saved)

        browser.post(f'/admin/users/{uid}/change-password', data={'password': 'changed-pass'})

        assert other_ipad.emit('refresh_display', {}, callback=True)['code'] == 'auth'
        # A copy of the old cookie: over HTTP, and as a socket opened after the change
        assert stolen.get('/admin/').status_code == 302
        stale = app.test_client()
        with stale.session_transaction() as s:
            s.update(saved)
        stale_socket = socketio.test_client(app, flask_test_client=stale)
        assert stale_socket.emit('refresh_display', {}, callback=True)['code'] == 'auth'
        other_ipad.disconnect()
        stale_socket.disconnect()

    def test_a_later_change_by_another_admin_still_logs_the_tab_out(self, app, authenticated_client):
        uid = _add_admin(app, 'boss')
        browser = _login(app, 'boss')
        ipad_tab = socketio.test_client(app, flask_test_client=browser)
        browser.post(f'/admin/users/{uid}/change-password', data={'password': 'changed-pass'})
        assert _accepted(ipad_tab.emit('refresh_display', {}, callback=True))

        authenticated_client.post(f'/admin/users/{uid}/change-password',
                                  data={'password': 'reset-by-other'})
        assert ipad_tab.emit('refresh_display', {}, callback=True)['code'] == 'auth'
        assert browser.get('/admin/').status_code == 302
        ipad_tab.disconnect()

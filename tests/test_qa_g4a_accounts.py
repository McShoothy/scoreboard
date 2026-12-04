"""QA fixes, group G4a: accounts, auth and config.

- Deleting a user, changing a password or logging out ends the session on
  every request and socket event (C6), also when a user id is reused.
- Auth failures are visible: JSON 401 {code: 'auth'} for fetch calls, an
  `auth_required` event plus an {ok: false, code: 'auth'} ack for sockets.
- Login lockout after repeated failures.
- API tokens page: no crash with an expiring token, the one-time token stays
  until Done, every admin sees every token, deleting a user with tokens works.
- First login (C7): random password, ADMIN_PASSWORD replaces the built-in
  default, set-admin-password CLI command, Heroku without Postgres refuses,
  SECRET_KEY warning, clear message when the database can't be reached.
"""
import importlib
import json
import logging
from datetime import timedelta

import pytest

from app import BUILTIN_DEFAULT_HASH, EPHEMERAL_SQLITE_MESSAGE, create_app, db, socketio
from app.models import Admin, APIToken, AuditLog, Tournament, utc_now

# The module (app.blueprints re-exports a Blueprint under the same name)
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


FETCH = {'Sec-Fetch-Mode': 'cors'}


def _accepted(ack):
    """A socket ack that is not a refusal (handlers may return nothing: [])."""
    return not (isinstance(ack, dict) and ack.get('ok') is False)


# ------------------------------------------------------------ revoked sessions

class TestRevokedSessions:
    def test_deleted_user_is_logged_out_everywhere(self, app, authenticated_client):
        uid = _add_admin(app, 'volunteer')
        volunteer = _login(app, 'volunteer')
        assert volunteer.get('/admin/tournaments').status_code == 200

        r = authenticated_client.post(f'/admin/users/{uid}/delete')
        assert r.status_code == 302

        r = volunteer.get('/admin/tournaments')
        assert r.status_code == 302 and '/login' in r.headers['Location']
        r = volunteer.get('/api/tournament/1/last-result')
        assert r.status_code == 401 and r.get_json()['code'] == 'auth'
        # A deleted user can't create things any more
        r = volunteer.post('/admin/tournaments', data={'name': 'Ghost Cup', 'format': 'round_robin'})
        assert r.status_code == 302 and '/login' in r.headers['Location']
        with app.app_context():
            assert not Tournament.query.filter_by(name='Ghost Cup').first()

    def test_changed_password_logs_out_old_sessions(self, app, authenticated_client):
        uid = _add_admin(app, 'scorer')
        ipad = _login(app, 'scorer')
        r = authenticated_client.post(f'/admin/users/{uid}/change-password',
                                      data={'password': 'brand-new-pass'})
        assert r.status_code == 302
        r = ipad.get('/admin/')
        assert r.status_code == 302 and '/login' in r.headers['Location']
        _login(app, 'scorer', 'brand-new-pass')  # the new password works

    def test_changing_your_own_password_keeps_you_logged_in(self, app):
        uid = _add_admin(app, 'boss')
        browser = _login(app, 'boss')
        other_device = _login(app, 'boss', ip='10.0.0.2')
        r = browser.post(f'/admin/users/{uid}/change-password', data={'password': 'changed-pass'},
                         follow_redirects=True)
        assert r.status_code == 200 and b'logged out' in r.data
        assert browser.get('/admin/').status_code == 200
        assert other_device.get('/admin/').status_code == 302

    def test_reused_user_id_does_not_inherit_the_old_session(self, app, authenticated_client):
        uid = _add_admin(app, 'temp')
        stale = _login(app, 'temp')
        authenticated_client.post(f'/admin/users/{uid}/delete')
        authenticated_client.post('/admin/users/add', data={'username': 'newbie',
                                                            'password': 'password456'})
        with app.app_context():
            assert Admin.query.filter_by(username='newbie').one().id == uid  # SQLite reuses it
        r = stale.get('/admin/')
        assert r.status_code == 302 and '/login' in r.headers['Location']

    def test_deactivated_user_is_logged_out(self, app):
        uid = _add_admin(app, 'helper')
        client = _login(app, 'helper')
        with app.app_context():
            db.session.get(Admin, uid).is_active = False
            db.session.commit()
        assert client.get('/admin/').status_code == 302

    def test_logout_also_ends_a_copied_cookie(self, app):
        _add_admin(app, 'op')
        client = _login(app, 'op')
        copy = app.test_client()
        with client.session_transaction() as s:
            saved = dict(s)
        with copy.session_transaction() as s:
            s.update(saved)
        assert copy.get('/admin/').status_code == 200
        client.get('/logout')
        assert copy.get('/admin/').status_code == 302

    def test_session_from_before_fingerprints_still_works_and_gets_bound(self, app, authenticated_client):
        assert authenticated_client.get('/admin/').status_code == 200
        with authenticated_client.session_transaction() as s:
            assert s.get('admin_fp')
        with app.app_context():
            db.session.get(Admin, 1).set_password('another-pass')
            db.session.commit()
        assert authenticated_client.get('/admin/').status_code == 302


# ------------------------------------------------------------ visible auth failures

class TestAuthFailuresAreVisible:
    def test_fetch_to_admin_route_gets_json_401(self, client):
        r = client.post('/admin/api-tokens/1/revoke', headers=FETCH)
        assert r.status_code == 401
        assert r.get_json() == {'error': auth_module.AUTH_ERROR, 'code': 'auth'}
        r = client.post('/admin/api-tokens/create', json={'name': 'x'})
        assert r.status_code == 401 and r.get_json()['code'] == 'auth'
        r = client.post('/admin/api-tokens/1/delete')  # a bodyless fetch() without Sec-Fetch headers
        assert r.status_code == 401

    def test_page_navigation_still_redirects_to_login(self, client):
        r = client.get('/admin/', headers={'Sec-Fetch-Mode': 'navigate',
                                           'Accept': 'text/html,application/xhtml+xml,*/*;q=0.8'})
        assert r.status_code == 302 and '/login' in r.headers['Location']
        r = client.post('/admin/users/add', data={'username': 'x', 'password': 'y' * 8})
        assert r.status_code == 302 and '/login' in r.headers['Location']
        r = client.head('/admin/')  # HEAD is a GET without the body (link checkers, monitors)
        assert r.status_code == 302 and '/login' in r.headers['Location']

    def test_api_routes_answer_with_code_auth(self, client):
        r = client.get('/api/tournament/1/last-result')
        assert r.status_code == 401 and r.get_json()['code'] == 'auth'

    def test_socket_event_when_logged_out_is_refused_visibly(self, app, client):
        sio = socketio.test_client(app, flask_test_client=client)
        ack = sio.emit('refresh_display', {}, callback=True)
        assert ack == {'ok': False, 'code': 'auth', 'error': auth_module.AUTH_ERROR}
        # (server_info, the code version, is sent to every page on connect)
        received = [m for m in sio.get_received() if m['name'] != 'server_info']
        assert [m['name'] for m in received] == ['auth_required']
        assert received[0]['args'][0]['error'] == auth_module.AUTH_ERROR
        sio.disconnect()

    def test_open_socket_stops_working_after_logout(self, app):
        _add_admin(app, 'ipad')
        client = _login(app, 'ipad')
        sio = socketio.test_client(app, flask_test_client=client)
        assert _accepted(sio.emit('refresh_display', {}, callback=True))
        client.get('/logout')
        ack = sio.emit('refresh_display', {}, callback=True)
        assert ack['code'] == 'auth'
        sio.disconnect()

    def test_open_socket_stops_working_after_user_is_deleted(self, app, authenticated_client):
        uid = _add_admin(app, 'gone')
        client = _login(app, 'gone')
        sio = socketio.test_client(app, flask_test_client=client)
        assert _accepted(sio.emit('refresh_display', {}, callback=True))
        authenticated_client.post(f'/admin/users/{uid}/delete')
        assert sio.emit('refresh_display', {}, callback=True)['code'] == 'auth'
        with app.app_context():
            actors = [r.actor for r in AuditLog.query.filter_by(action='display.refresh')]
            assert actors == ['gone']  # only the event before the delete went through
        sio.disconnect()

    def test_every_socket_handler_sees_the_checked_session(self, app, authenticated_client):
        """Handlers without socket_login_required (winner_pending checks
        'admin_id' in session itself) see a revoked session as logged out."""
        uid = _add_admin(app, 'probe')
        client = _login(app, 'probe')
        sio = socketio.test_client(app, flask_test_client=client)

        @socketio.on('qa_g4a_probe')
        def probe(data=None):
            from flask import session
            return 'admin_id' in session

        assert sio.emit('qa_g4a_probe', {}, callback=True) is True
        authenticated_client.post(f'/admin/users/{uid}/delete')
        assert sio.emit('qa_g4a_probe', {}, callback=True) is False
        sio.disconnect()


# ------------------------------------------------------------ login lockout

class TestLoginLockout:
    def test_lockout_after_five_failures_skips_the_password_check(self, app, client, monkeypatch):
        for _ in range(4):
            assert client.post('/login', data={'username': 'testadmin', 'password': 'nope'}).status_code == 200
        r = client.post('/login', data={'username': 'testadmin', 'password': 'nope'})
        assert r.status_code == 429 and b'Too many failed logins' in r.data

        checked = []
        monkeypatch.setattr(Admin, 'check_password', lambda self, pw: checked.append(pw) or True)
        r = client.post('/login', data={'username': 'testadmin', 'password': 'testpassword'})
        assert r.status_code == 429 and not checked
        with client.session_transaction() as s:
            assert 'admin_id' not in s
        with app.app_context():
            (row,) = AuditLog.query.filter_by(action='auth.login_locked').all()
            details = json.loads(row.details)
            assert details['failed_total'] == 5 and details['locked'] == 'ip'

    def test_lock_expires_and_doubles(self, app, client, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(auth_module.time, 'monotonic', lambda: now[0])
        for _ in range(5):
            client.post('/login', data={'username': 'testadmin', 'password': 'nope'})
        now[0] += 61
        r = client.post('/login', data={'username': 'testadmin', 'password': 'testpassword'})
        assert r.status_code == 302  # unlocked after a minute; success clears the counters
        client.get('/logout')
        for _ in range(5):
            client.post('/login', data={'username': 'testadmin', 'password': 'nope'})
        now[0] += 61
        for _ in range(4):
            assert client.post('/login', data={'username': 'testadmin', 'password': 'nope'}).status_code == 200
        r = client.post('/login', data={'username': 'testadmin', 'password': 'nope'})
        assert r.status_code == 429 and b'2 minutes' in r.data  # second lock: twice as long
        now[0] += 61
        r = client.post('/login', data={'username': 'testadmin', 'password': 'testpassword'})
        assert r.status_code == 429
        now[0] += 60
        r = client.post('/login', data={'username': 'testadmin', 'password': 'testpassword'})
        assert r.status_code == 302

    def test_other_addresses_are_not_locked_out(self, app):
        attacker = app.test_client()
        attacker.environ_base['REMOTE_ADDR'] = '10.9.9.9'
        for _ in range(6):
            attacker.post('/login', data={'username': 'testadmin', 'password': 'nope'})
        operator = app.test_client()
        operator.environ_base['REMOTE_ADDR'] = '10.0.0.5'
        assert operator.post('/login', data={'username': 'testadmin',
                                             'password': 'testpassword'}).status_code == 302

    def test_username_lock_slows_guessing_from_many_addresses(self, app):
        for i in range(20):
            c = app.test_client()
            c.environ_base['REMOTE_ADDR'] = f'10.1.0.{i}'
            c.post('/login', data={'username': 'testadmin', 'password': 'nope'})
        c = app.test_client()
        c.environ_base['REMOTE_ADDR'] = '10.2.0.1'
        r = c.post('/login', data={'username': 'TestAdmin ', 'password': 'testpassword'})
        assert r.status_code == 429


# ------------------------------------------------------------ API tokens

class TestApiTokens:
    def test_page_renders_with_expiring_and_expired_tokens(self, app, authenticated_client):
        r = authenticated_client.post('/admin/api-tokens/create',
                                      json={'name': 'Stream overlay', 'expires_days': 7})
        assert r.get_json()['success']
        with app.app_context():
            old, _ = APIToken.create_token('Old', admin_id=1, expires_at=utc_now() - timedelta(days=1))
            db.session.add(old)
            db.session.commit()
        r = authenticated_client.get('/admin/api-tokens')
        assert r.status_code == 200
        page = r.get_data(as_text=True)
        assert 'Stream overlay' in page and 'Active' in page and 'Expired' in page
        assert (utc_now() + timedelta(days=7)).strftime('%Y-%m-%d') in page

    def test_new_token_stays_until_done(self, authenticated_client):
        page = authenticated_client.get('/admin/api-tokens').get_data(as_text=True)
        assert 'location.reload(), 3000' not in page
        assert "Done, I've copied it" in page and 'function tokenDone' in page

    def test_every_admin_sees_and_can_revoke_every_token(self, app, authenticated_client):
        _add_admin(app, 'bob')
        bob = _login(app, 'bob')
        token_id = bob.post('/admin/api-tokens/create', json={'name': 'bobtok'}).get_json()['token_info']['id']
        page = authenticated_client.get('/admin/api-tokens').get_data(as_text=True)
        assert 'bobtok' in page and 'bob' in page
        listed = authenticated_client.get('/admin/api-tokens/list').get_json()['tokens']
        assert [t['name'] for t in listed] == ['bobtok']
        r = authenticated_client.post(f'/admin/api-tokens/{token_id}/revoke', headers=FETCH)
        assert r.status_code == 200 and r.get_json()['success']
        r = authenticated_client.post(f'/admin/api-tokens/{token_id}/delete', headers=FETCH)
        assert r.status_code == 200
        assert authenticated_client.post('/admin/api-tokens/999/delete', headers=FETCH).status_code == 404

    def test_deleting_a_user_with_tokens_deletes_them(self, app, authenticated_client):
        uid = _add_admin(app, 'bob')
        bob = _login(app, 'bob')
        raw = bob.post('/admin/api-tokens/create', json={'name': 'live'}).get_json()['token']
        revoked_id = bob.post('/admin/api-tokens/create', json={'name': 'old'}).get_json()['token_info']['id']
        bob.post(f'/admin/api-tokens/{revoked_id}/revoke', headers=FETCH)
        bob.post('/admin/tournaments', data={'name': 'Bob Cup', 'format': 'round_robin'})
        with app.app_context():
            cup_url = f'/ext/v1/tournament/{Tournament.query.filter_by(name="Bob Cup").one().id}'
        headers = {'Authorization': f'Bearer {raw}'}
        assert app.test_client().get(cup_url, headers=headers).status_code == 200

        r = authenticated_client.post(f'/admin/users/{uid}/delete', follow_redirects=True)
        assert r.status_code == 200 and b'2 API tokens' in r.data
        with app.app_context():
            assert db.session.get(Admin, uid) is None
            assert APIToken.query.count() == 0
            cup = Tournament.query.filter_by(name='Bob Cup').one()
            assert cup.owner_id is None  # every admin still sees it
            row = AuditLog.query.filter_by(action='user.delete').one()
            assert len(json.loads(row.details)['api_tokens_deleted']) == 2
            assert raw not in row.details
        assert app.test_client().get(cup_url, headers=headers).status_code == 401


# ------------------------------------------------------------ first login and startup

def _admin_db(tmp_path, password_hash):
    """A database that already has user 'admin' with the given hash."""
    path = tmp_path / 'app.db'
    app = create_app(_cfg(f'sqlite:///{path}'))
    with app.app_context():
        user = Admin.query.filter_by(username='admin').one()
        user.password_hash = password_hash
        db.session.commit()
    _dispose(app)
    return f'sqlite:///{path}'


class TestFirstLogin:
    def test_new_database_without_admin_password_gets_a_random_printed_password(
            self, tmp_path, monkeypatch, caplog):
        monkeypatch.delenv('ADMIN_PASSWORD', raising=False)
        caplog.set_level(logging.WARNING, logger='app')
        app = create_app(_cfg(f'sqlite:///{tmp_path / "new.db"}'))
        try:
            box = next(r.getMessage() for r in caplog.records if 'FIRST LOGIN' in r.getMessage())
            password = box.split('password: ')[1].split()[0]
            assert len(password) >= 12
            with app.app_context():
                user = Admin.query.filter_by(username='admin').one()
                assert user.check_password(password)
                assert user.password_hash != BUILTIN_DEFAULT_HASH
                assert password not in ''.join(r.details or '' for r in AuditLog.query.all())
            _login(app, 'admin', password)
        finally:
            _dispose(app)

    def test_admin_password_replaces_the_builtin_default(self, tmp_path, monkeypatch, caplog):
        url = _admin_db(tmp_path, BUILTIN_DEFAULT_HASH)
        monkeypatch.setenv('ADMIN_PASSWORD', 'qa-pass-123')
        caplog.set_level(logging.INFO, logger='app')
        app = create_app(_cfg(url))
        try:
            with app.app_context():
                assert Admin.query.filter_by(username='admin').one().check_password('qa-pass-123')
                assert AuditLog.query.filter_by(action='user.password').count() == 1
            assert any('built-in default' in r.getMessage() for r in caplog.records)
            _login(app, 'admin', 'qa-pass-123')
        finally:
            _dispose(app)

    def test_builtin_default_without_admin_password_warns_and_keeps_it(self, tmp_path, monkeypatch, caplog):
        url = _admin_db(tmp_path, BUILTIN_DEFAULT_HASH)
        monkeypatch.delenv('ADMIN_PASSWORD', raising=False)
        caplog.set_level(logging.WARNING, logger='app')
        app = create_app(_cfg(url))
        try:
            with app.app_context():
                assert Admin.query.filter_by(username='admin').one().password_hash == BUILTIN_DEFAULT_HASH
            assert any('set-admin-password' in r.getMessage() for r in caplog.records)
        finally:
            _dispose(app)

    def test_admin_password_never_overwrites_a_chosen_password(self, tmp_path, monkeypatch):
        from werkzeug.security import generate_password_hash
        url = _admin_db(tmp_path, generate_password_hash('my-own-choice'))
        monkeypatch.setenv('ADMIN_PASSWORD', 'qa-pass-123')
        app = create_app(_cfg(url))
        try:
            with app.app_context():
                user = Admin.query.filter_by(username='admin').one()
                assert user.check_password('my-own-choice') and not user.check_password('qa-pass-123')
        finally:
            _dispose(app)


class TestSetAdminPasswordCommand:
    def test_resets_an_existing_admin_and_logs_out_its_sessions(self, app):
        browser = _login(app, 'testadmin', 'testpassword')
        result = app.test_cli_runner().invoke(
            args=['set-admin-password', 'testadmin', '--password', 'recovered-123'])
        assert result.exit_code == 0, result.output
        assert 'Password set' in result.output
        with app.app_context():
            assert Admin.query.filter_by(username='testadmin').one().check_password('recovered-123')
            assert AuditLog.query.filter_by(action='user.password').count() == 1
        assert browser.get('/admin/').status_code == 302

    def test_creates_a_missing_admin_with_a_prompted_password(self, app):
        result = app.test_cli_runner().invoke(args=['set-admin-password', 'rescue'],
                                              input='rescue-pass-1\nrescue-pass-1\n')
        assert result.exit_code == 0, result.output
        with app.app_context():
            user = Admin.query.filter_by(username='rescue').one()
            assert user.is_active and user.check_password('rescue-pass-1')

    def test_defaults_to_admin_and_reactivates_it(self, app):
        with app.app_context():
            db.session.get(Admin, 1).is_active = False
            db.session.commit()
        result = app.test_cli_runner().invoke(args=['set-admin-password', '--password', 'back-again-1'])
        assert result.exit_code == 0, result.output
        with app.app_context():
            user = Admin.query.filter_by(username='admin').one()
            assert user.is_active and user.check_password('back-again-1')

    def test_refuses_a_short_password(self, app):
        result = app.test_cli_runner().invoke(args=['set-admin-password', '--password', 'short'])
        assert result.exit_code != 0 and 'at least 8' in result.output

    def test_startup_skips_the_default_admin_for_this_command(self, monkeypatch):
        import sys
        from app import _flask_cli_command
        monkeypatch.setenv('FLASK_RUN_FROM_CLI', 'true')
        monkeypatch.setattr(sys, 'argv', ['flask', '--app', 'run', 'set-admin-password', 'admin'])
        assert _flask_cli_command() == 'set-admin-password'


class TestHerokuAndConfig:
    def test_heroku_refuses_sqlite(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv('DYNO', 'web.1')
        monkeypatch.delenv('ALLOW_EPHEMERAL_SQLITE', raising=False)
        with pytest.raises(RuntimeError) as err:
            create_app(_cfg(f'sqlite:///{tmp_path / "x.db"}'))
        assert str(err.value) == EPHEMERAL_SQLITE_MESSAGE
        assert 'heroku addons:create heroku-postgresql' in str(err.value)
        assert not (tmp_path / 'x.db').exists()

    def test_heroku_sqlite_override(self, tmp_path, monkeypatch, caplog):
        monkeypatch.setenv('DYNO', 'web.1')
        monkeypatch.setenv('ALLOW_EPHEMERAL_SQLITE', '1')
        caplog.set_level(logging.WARNING, logger='app')
        app = create_app(_cfg(f'sqlite:///{tmp_path / "x.db"}'))
        _dispose(app)
        assert any('ALL DATA IS LOST' in r.getMessage() for r in caplog.records)

    def test_heroku_postgres_is_fine(self, monkeypatch):
        from app import _check_persistent_database

        class FakeApp:
            config = {'SQLALCHEMY_DATABASE_URI': 'postgresql+psycopg2://u:p@h/d'}
        monkeypatch.setenv('DYNO', 'web.1')
        _check_persistent_database(FakeApp())  # no exception

    def test_local_sqlite_is_fine(self, tmp_path, monkeypatch):
        monkeypatch.delenv('DYNO', raising=False)
        app = create_app(_cfg(f'sqlite:///{tmp_path / "x.db"}'))
        _dispose(app)

    def test_missing_secret_key_is_logged(self, tmp_path, monkeypatch, caplog):
        caplog.set_level(logging.WARNING, logger='app')
        monkeypatch.setenv('DYNO', 'web.1')
        monkeypatch.setenv('ALLOW_EPHEMERAL_SQLITE', '1')
        app = create_app(_cfg(f'sqlite:///{tmp_path / "x.db"}', SECRET_KEY_FROM_ENV=False))
        _dispose(app)
        assert any('SECRET_KEY is not set' in r.getMessage() and 'heroku config:set' in r.getMessage()
                   for r in caplog.records)

    def test_unreachable_database_is_not_called_a_failed_upgrade(self, tmp_path, caplog):
        caplog.set_level(logging.CRITICAL, logger='app')
        with pytest.raises(Exception):
            create_app(_cfg(f'sqlite:///{tmp_path}/no/such/dir/app.db', AUTO_MIGRATE=True))
        messages = ' '.join(r.getMessage() for r in caplog.records)
        assert 'Cannot connect to the database' in messages
        assert 'unable to open database file' in messages
        assert 'Do NOT restore' in messages and 'upgrade FAILED' not in messages

    def test_failed_upgrade_message_does_not_say_restore(self, tmp_path, monkeypatch, caplog):
        import app.db_upgrade as db_upgrade

        def broken():
            raise RuntimeError('migration 0004 exploded')
        monkeypatch.setattr(db_upgrade, 'upgrade_database', broken)
        caplog.set_level(logging.CRITICAL, logger='app')
        with pytest.raises(RuntimeError):
            create_app(_cfg(f'sqlite:///{tmp_path / "x.db"}', AUTO_MIGRATE=True))
        (message,) = [r.getMessage() for r in caplog.records if r.levelno == logging.CRITICAL]
        assert 'upgrade FAILED' in message and 'migration 0004 exploded' in message
        assert 'rolled back' in message and 'Do NOT restore' in message


def test_offline_tap_replay_is_not_dropped():
    """The iPad replays queued taps in one polling payload: more than
    engine.io's default of 16 packets must be accepted."""
    from engineio import packet
    from engineio.payload import Payload
    assert Payload.max_decode_packets >= 200
    taps = [packet.Packet(packet.MESSAGE, data=f'42["update_score",{{"team1_delta":1,"n":{i}}}]')
            for i in range(200)]
    assert len(Payload(encoded_payload=Payload(packets=taps).encode()).packets) == 200


def test_login_page_explains_the_first_login(client):
    page = client.get('/login').get_data(as_text=True)
    assert 'ADMIN_PASSWORD' in page and 'set-admin-password' in page

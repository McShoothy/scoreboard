"""
QA round 2, group H5: event health (app/health.py, app/presence.py,
health.js) and the operator docs (README, .env.example).
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from app import db, health, presence, socketio
from app.brackets import complete_match_with_winner, generate_bracket
from app.models import Admin, DisplayState, Match, Team, Tournament

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
WERKZEUG = {'SERVER_SOFTWARE': 'Werkzeug/3.0.1 Python/3.11.9'}


def _tournament(name='Arena', teams=4, fmt='single_elimination'):
    t = Tournament(name=name, format=fmt, registration_code=None)
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(teams):
        team = Team(name=f'{name[:12]} {i}', player1='a', player2='b', tournament_id=t.id)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    generate_bracket(t.id, fmt, ids)
    t.status = 'in_progress'
    db.session.commit()
    return t.id


def _play_out(tid):
    """Decide every match of the tournament (team 1 wins), in order."""
    while True:
        m = (Match.query.filter(Match.tournament_id == tid, Match.is_completed.is_(False),
                                Match.team1_id.isnot(None), Match.team2_id.isnot(None))
             .order_by(Match.round_number, Match.match_number).first())
        if m is None:
            return
        m.team1_score, m.team2_score = 2, 1
        complete_match_with_winner(m, m.team1_id)
        db.session.commit()


def _health(client, **kwargs):
    r = client.get('/api/health', **kwargs)
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def _card(data, tid):
    return next(t for t in data['tournaments'] if t['id'] == tid)


def _user(app, username, password='op-password-1'):
    with app.app_context():
        user = Admin(username=username)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        return user.id


def _login(app, username, password='op-password-1', ip='10.0.0.7'):
    client = app.test_client()
    client.environ_base['REMOTE_ADDR'] = ip
    r = client.post('/login', data={'username': username, 'password': password})
    assert r.status_code == 302, r.data[:300]
    return client


def _ipad(app, client, tid):
    """The iPad page's socket for a logged-in browser."""
    sio = socketio.test_client(app, flask_test_client=client)
    sio.emit('join_tournament', {'tournament_id': tid, 'page': 'ipad'})
    sio.get_received()
    return sio


def _auth_required(sio):
    return [m for m in sio.get_received() if m['name'] == 'auth_required']


# ---------------------------------------------------------------- R3.3

class TestEndedLoginsAreNotControllers:
    """An iPad whose login ended is told at once and is no controller."""

    def test_presence_keeps_the_login_it_connected_with(self, app):
        uid = _user(app, 'op1')
        with app.app_context():
            tid = _tournament()
        _ipad(app, _login(app, 'op1'), tid)
        (entry,) = presence.connections()
        assert entry['kind'] == 'controller' and entry['admin_id'] == uid
        assert entry['admin_fp'] and entry['login_id']

    @pytest.mark.parametrize('how', ['deleted', 'password', 'deactivated', 'logout'])
    def test_health_ends_the_socket_and_stops_counting_it(self, app, authenticated_client, how):
        uid = _user(app, 'op2')
        with app.app_context():
            tid = _tournament()
        browser = _login(app, 'op2')
        sio = _ipad(app, browser, tid)
        assert _card(_health(authenticated_client), tid)['controllers'] == 1
        assert _auth_required(sio) == []

        if how == 'logout':
            browser.get('/logout')  # e.g. in another tab of the iPad's browser
        else:
            with app.app_context():
                user = db.session.get(Admin, uid)
                if how == 'deleted':
                    db.session.delete(user)
                elif how == 'password':
                    user.set_password('changed-password-2')
                else:
                    user.is_active = False
                db.session.commit()

        data = _health(authenticated_client)
        card = _card(data, tid)
        assert card['controllers'] == 0
        assert f'{card["name"]} has no iPad or admin page connected' in card['warnings']
        assert data['server']['connections']['controller'] == 0
        (msg,) = _auth_required(sio)
        assert msg['args'][0]['error'].startswith('You are logged out')
        # Told once: the next poll changes nothing
        _health(authenticated_client)
        assert _auth_required(sio) == []
        # Its next event is refused, as before
        ack = sio.emit('start_countdown', {'tournament_id': tid}, callback=True)
        assert ack['ok'] is False and ack['code'] == 'auth'

    def test_a_valid_login_stays_a_controller(self, app, authenticated_client):
        _user(app, 'op3')
        with app.app_context():
            tid = _tournament()
        sio = _ipad(app, _login(app, 'op3'), tid)
        for _ in range(2):
            assert _card(_health(authenticated_client), tid)['controllers'] == 1
        assert _auth_required(sio) == []

    def test_end_live_sockets_by_user_keeps_the_named_login(self, app):
        uid = _user(app, 'op4')
        with app.app_context():
            tid = _tournament()
        first, second = _login(app, 'op4'), _login(app, 'op4')
        sio1, sio2 = _ipad(app, first, tid), _ipad(app, second, tid)
        with second.session_transaction() as s:
            keep = s['login_id']
        ended = presence.end_live_sockets(admin_id=uid, keep_login_id=keep)
        assert len(ended) == 1
        assert len(_auth_required(sio1)) == 1 and _auth_required(sio2) == []
        assert presence.counts()['controller'] == 1

    def test_end_live_sockets_by_login(self, app):
        _user(app, 'op5')
        with app.app_context():
            tid = _tournament()
        browser = _login(app, 'op5')
        sio = _ipad(app, browser, tid)
        with browser.session_transaction() as s:
            login_id = s['login_id']
        assert presence.end_live_sockets(login_id=login_id) != []
        assert len(_auth_required(sio)) == 1
        (entry,) = presence.connections()
        assert entry['kind'] == 'viewer' and entry['admin_id'] is None
        assert presence.end_live_sockets() == []  # nothing named: nothing ended

    def test_a_tv_page_of_an_ended_login_stays_a_tv(self):
        presence.reset()
        presence.connected('sid-tv', 'controller', admin='op')
        with presence._lock:
            presence._connections['sid-tv']['admin_id'] = 99
        presence.joined_tv('sid-tv', 'ABC123')
        assert presence.revoke(admin_id=99) == ['sid-tv']
        assert presence.counts() == {'tv': 1, 'controller': 0, 'viewer': 0}
        presence.left_tv('sid-tv', 'ABC123')
        assert presence.counts() == {'tv': 0, 'controller': 0, 'viewer': 1}


# ---------------------------------------------------------------- r0.5

class TestFinishedTournament:
    @pytest.mark.parametrize('mode,shows', [(None, 'champion'), ('waiting', 'champion'),
                                            ('winner', 'champion'), ('scoreboard', 'champion'),
                                            ('bracket', 'bracket'), ('message', 'message')])
    def test_screens_show_the_champion(self, app, authenticated_client, mode, shows):
        with app.app_context():
            tid = _tournament('Sumo Open')
            _play_out(tid)
            if mode:
                state = DisplayState.for_tournament(tid)
                state.mode = mode
                db.session.commit()
        card = _card(_health(authenticated_client), tid)
        assert card['phase'] == 'finished'
        assert card['display']['shows'] == shows
        # finishing puts the screens on the champion (mode 'winner') by itself
        assert card['display']['mode'] == (mode or 'winner')

    def test_a_running_tournament_shows_its_mode(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament()
        assert _card(_health(authenticated_client), tid)['display']['shows'] == 'waiting'

    def test_last_activity_survives_a_restart(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Sumo Open')
            _play_out(tid)
        presence.reset()  # what a server restart does to the in-memory record
        age = _card(_health(authenticated_client), tid)['last_activity_age_s']
        assert age is not None and age < 60


# ---------------------------------------------------------------- r0.0

class TestServerMode:
    def test_dev_server_is_amber_and_says_what_to_do(self, authenticated_client):
        data = _health(authenticated_client, environ_base=WERKZEUG)
        assert data['server']['realtime_ok'] is True and data['server']['dev_server'] is True
        (warning,) = [w for w in data['warnings'] if 'development server' in w]
        assert health.GUNICORN_LAPTOP_COMMAND in warning and 'README' in warning
        assert '-b 0.0.0.0:5001' in warning  # gunicorn alone only listens on 127.0.0.1
        assert not any('fallback' in w for w in data['warnings'])
        assert data['status'] == 'amber'

    def test_threading_under_another_server_is_red_with_the_fix(self, authenticated_client):
        data = _health(authenticated_client, environ_base={'SERVER_SOFTWARE': 'gunicorn/23.0.0'})
        assert data['server']['realtime_ok'] is False and data['server']['dev_server'] is False
        (warning,) = [w for w in data['warnings'] if 'fallback' in w]
        assert health.GUNICORN_COMMAND in warning
        assert data['status'] == 'red'


# ---------------------------------------------------------------- R0.1

class TestLocalAddressNote:
    @pytest.mark.parametrize('host,local', [
        ('localhost', True), ('LOCALHOST', True), ('app.localhost', True), ('127.0.0.1', True),
        ('127.1.2.3', True), ('[::1]', True), ('::1', True), ('0.0.0.0', True), ('[::]', True),
        ('192.168.1.20', False),
        ('my-event.herokuapp.com', False), ('', False), (None, False)])
    def test_is_local_only_host(self, host, local):
        assert health.is_local_only_host(host) is local

    def test_note_names_the_lan_address(self, app, monkeypatch):
        monkeypatch.setattr(health, 'lan_address', lambda: '192.168.1.20')
        with app.test_request_context('/api/health', base_url='http://127.0.0.1:5001'):
            note = health.local_address_note()
        assert 'only works on this computer' in note and 'http://192.168.1.20:5001' in note
        with app.test_request_context('/api/health', base_url='http://192.168.1.20:5001'):
            assert health.local_address_note() is None
        monkeypatch.setattr(health, 'lan_address', lambda: None)
        with app.test_request_context('/api/health', base_url='http://localhost:5001'):
            assert "this laptop's network address" in health.local_address_note()

    def test_health_shows_it_as_a_note_not_a_warning(self, app, monkeypatch):
        client = app.test_client()
        with client.session_transaction(base_url='http://127.0.0.1:5001') as s:
            s['admin_id'] = 1
            s['admin_username'] = 'testadmin'
        data = _health(client, base_url='http://127.0.0.1:5001')
        assert data['server']['local_address'] is True
        assert any('only works on this computer' in n for n in data['notes'])
        assert not any('only works on this computer' in w for w in data['warnings'])

        client = app.test_client()
        with client.session_transaction(base_url='http://10.1.2.3:5001') as s:
            s['admin_id'] = 1
        data = _health(client, base_url='http://10.1.2.3:5001')
        assert data['notes'] == [] and data['server']['local_address'] is False

    def test_lan_address_never_raises(self):
        address = health.lan_address()
        assert address is None or re.fullmatch(r'\d+\.\d+\.\d+\.\d+', address)


# ---------------------------------------------------------------- C11 version

class TestAppVersion:
    def test_without_git_or_env_it_is_a_code_hash(self, monkeypatch):
        for name in ('SOURCE_VERSION', 'HEROKU_SLUG_COMMIT', 'HEROKU_RELEASE_VERSION'):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(health, '_version_cache', [])
        monkeypatch.setattr(health, '_git_sha', lambda: None)
        version = health.app_version()
        assert re.fullmatch(r'build-[0-9a-f]{12}', version)
        assert health.app_version() == version  # computed once
        assert version == f'build-{health._code_hash()}'

    def test_code_hash_changes_with_the_code(self, monkeypatch):
        before = health._code_hash()
        real_open = open

        def patched_open(path, mode='r', *args, **kwargs):
            f = real_open(path, mode, *args, **kwargs)
            if str(path).endswith('run.py') and 'b' in mode:
                data = f.read() + b'\n# hotfix\n'
                f.close()
                import io
                return io.BytesIO(data)
            return f
        monkeypatch.setattr('builtins.open', patched_open)
        assert health._code_hash() != before

    def test_heroku_slug_commit(self, monkeypatch):
        monkeypatch.delenv('SOURCE_VERSION', raising=False)
        monkeypatch.setenv('HEROKU_SLUG_COMMIT', 'abcdef123456')
        assert health.app_version() == 'abcdef123456'


# ---------------------------------------------------------------- health.js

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


@needs_node
class TestHealthScript:
    def test_champion_dev_server_and_notes(self, app, tmp_path, monkeypatch):
        monkeypatch.setattr(health, 'lan_address', lambda: '192.168.1.20')
        # flask run --host 0.0.0.0 (one bound to 127.0.0.1 gets another note)
        monkeypatch.setattr(health, '_listens_on_loopback', lambda: False)
        with app.app_context():
            tid = _tournament('Sumo Open')
            _play_out(tid)
        client = app.test_client()
        with client.session_transaction(base_url='http://localhost:5001') as s:
            s['admin_id'] = 1
        data = _health(client, base_url='http://localhost:5001', environ_base=WERKZEUG)
        out = _run_health_js(tmp_path, data)
        texts = [e['text'] for e in out['created']]
        assert 'Champion · dark-orange' in texts
        assert not any(t.startswith('Waiting / next match') for t in texts)
        realtime = out['elements']['srv-realtime']
        assert realtime['text'] == 'OK (threading, development server)'
        assert 'status-amber' in realtime['classes']
        notes = [e for e in out['created'] if e['className'] == 'alert alert-info mb-2']
        assert len(notes) == 1 and 'http://192.168.1.20:5001' in notes[0]['text']
        assert 'alert-warning' in out['elements']['health-banner']['classes']


# ---------------------------------------------------------------- docs

class TestDocs:
    readme = (ROOT / 'README.md').read_text()
    env = (ROOT / '.env.example').read_text()

    def test_venue_laptop_section(self):
        venue = self.readme.split('### Running from a laptop at the venue', 1)[1].split('### First login', 1)[0]
        for text in ('-b 0.0.0.0:5001 run:app', 'GeventWebSocketWorker -w 1', 'ipconfig getifaddr en0',
                     'not** `localhost`', 'same Wi-Fi', 'Firewall', '--host 0.0.0.0', 'SECRET_KEY'):
            assert text in venue, text
        # Health's development-server warning gives the same command as the README
        assert health.GUNICORN_LAPTOP_COMMAND in venue
        quick_start = self.readme.split('## Quick Start', 1)[1].split('### Running from a laptop', 1)[0]
        assert 'Running on the Flask development server' in quick_start

    def test_every_heroku_run_is_quoted(self):
        for name, text in (('README.md', self.readme), ('.env.example', self.env)):
            for line in text.splitlines():
                for m in re.finditer(r'heroku run (.*)', line):
                    rest = m.group(1)
                    if rest.startswith('"..."') or rest.startswith('...'):
                        continue
                    if rest.startswith('-a '):
                        rest = rest.split(' ', 2)[2]
                    assert rest.startswith('"flask --app run '), f'{name}: {line}'
        assert 'heroku run "flask --app run set-admin-password admin"' in self.readme
        assert 'heroku run "flask --app run db current"' in self.readme
        assert 'heroku run "flask --app run set-admin-password admin"' in self.env

    def test_checklist_secrets_step(self):
        deploy = self.readme.split('### Heroku', 1)[1].split('### Environment Variables', 1)[0]
        assert 'python -c' not in deploy
        assert 'SECRET_KEY=$(openssl rand -hex 32)' in deploy
        assert 'heroku config:get SECRET_KEY' in deploy
        step2 = deploy.split('# 2.', 1)[1].split('# 3.', 1)[0]
        assert 'An admin who already has a' in step2 and 'set-admin-password' in step2
        step1 = deploy.split('# 1.', 1)[1].split('# 2.', 1)[0]
        assert 'site is DOWN' in step1 and 'steps' in step1

    def test_reload_pages_after_a_deploy(self):
        deploy = self.readme.split('### Heroku', 1)[1].split('### Environment Variables', 1)[0]
        assert 'Reload every TV, iPad and admin page that was open before the deploy' in deploy
        assert deploy.index('Reload every TV') < deploy.index('heroku ps:restart')
        assert '(for example after a deploy)' in self.readme

    def test_round_two_behaviour_is_documented(self):
        running = self.readme.split('### Running the event', 1)[1].split('## External API', 1)[0]
        for text in ('sending…', 'never counts the same tap twice', 'gets the question again',
                     'asks first: confirming sends that match back to waiting', 'Tied for 1st', '**Reinstate**', '"Champion"',
                     'no longer counts as', 'without a new winner announcement'):
            assert text in running, text

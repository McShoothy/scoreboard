"""
Event health page: the live connection registry (app/presence.py), GET
/api/health, the /admin/health page and its script, and /ext/v1/health.
"""
from datetime import timedelta
import json
import pathlib
import re
import shutil
import subprocess

import pytest
from sqlalchemy import event

from app import db, presence, socketio
from app.brackets import generate_bracket
from app.models import AuditLog, DisplayState, Match, Team, Tournament, TVSession, utc_now

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
PAGE_CONFIG_RE = re.compile(r'<script id="page-config" type="application/json">(.*?)</script>', re.S)


def _tournament(name='Arena', teams=4, start=True, fmt='single_elimination'):
    t = Tournament(name=name, format=fmt, registration_code=None)
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(teams):
        team = Team(name=f'{name[:12]} {i}', player1='a', player2='b', tournament_id=t.id)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    if start:
        generate_bracket(t.id, fmt, ids)
        t.status = 'in_progress'
        db.session.commit()
    return t.id


def _ipad(app, tid):
    """An admin's iPad: logged in, socket joined to the tournament."""
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['admin_id'] = 1
        sess['admin_username'] = 'testadmin'
    sio = socketio.test_client(app, flask_test_client=client)
    sio.emit('join_tournament', {'tournament_id': tid})
    return client, sio


class Screen:
    """A TV browser on /display/live/<tid>, joined like live.js joins."""

    def __init__(self, app, tid):
        self.app = app
        self.client = app.test_client()
        html = self.client.get(f'/display/live/{tid}').get_data(as_text=True)
        self.code = json.loads(PAGE_CONFIG_RE.search(html).group(1))['tvCode']
        self.tid = tid
        self.connect()

    def connect(self):
        self.sio = socketio.test_client(self.app, flask_test_client=self.client)
        self.sio.emit('join_tournament', {'tournament_id': self.tid})
        self.sio.emit('join_tv', {'code': self.code})

    def reload(self):
        self.sio.disconnect()
        self.connect()


def _health(client):
    r = client.get('/api/health')
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def _card(data, tid):
    return next(t for t in data['tournaments'] if t['id'] == tid)


# ---------------------------------------------------------------- registry

class TestRegistry:
    def test_counts_follow_connect_join_disconnect(self, app):
        with app.app_context():
            tid = _tournament()
        assert presence.counts() == {'tv': 0, 'controller': 0, 'viewer': 0}

        viewer = socketio.test_client(app, flask_test_client=app.test_client())
        viewer.emit('join_tournament', {'tournament_id': tid})
        _, ipad = _ipad(app, tid)
        screen = Screen(app, tid)
        assert presence.counts() == {'tv': 1, 'controller': 1, 'viewer': 1}

        by_kind = {e['kind']: e for e in presence.connections()}
        assert by_kind['tv']['tv_code'] == screen.code
        assert by_kind['tv']['tournament_id'] == tid
        assert by_kind['controller']['tournament_id'] == tid
        assert by_kind['controller']['admin'] == 'testadmin'
        assert by_kind['viewer']['tournament_id'] == tid
        assert by_kind['tv']['connected_at'] <= by_kind['tv']['last_seen']

        ipad.disconnect()
        assert presence.counts() == {'tv': 1, 'controller': 0, 'viewer': 1}
        screen.sio.disconnect()
        viewer.disconnect()
        assert presence.counts() == {'tv': 0, 'controller': 0, 'viewer': 0}
        assert presence.connections() == []

    def test_tv_reload_is_not_double_counted(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament()
        screen = Screen(app, tid)
        screen.reload()
        screen.reload()
        assert presence.counts()['tv'] == 1
        assert [tv['tv_code'] for tv in _card(_health(authenticated_client), tid)['monitors']] == [screen.code]

    def test_reload_before_the_old_socket_times_out_shows_one_monitor(self, app, authenticated_client):
        """A reloaded monitor whose old socket has not been dropped yet still
        counts once: monitors are per TV code, the newest connection wins."""
        with app.app_context():
            tid = _tournament()
        screen = Screen(app, tid)
        old = screen.sio
        screen.connect()  # the old socket is still open
        assert presence.counts()['tv'] == 1  # counted per TV code
        assert sum(1 for e in presence.connections() if e['kind'] == 'tv') == 2
        monitors = _card(_health(authenticated_client), tid)['monitors']
        assert [m['tv_code'] for m in monitors] == [screen.code]
        old.disconnect()
        assert presence.counts()['tv'] == 1

    def test_tv_landing_page_is_an_unassigned_tv(self, app, authenticated_client):
        landing = app.test_client()
        landing.get('/display/')
        with app.app_context():
            code = TVSession.query.one().code
        sio = socketio.test_client(app, flask_test_client=landing)
        sio.emit('join_tv', {'code': code})
        data = _health(authenticated_client)
        assert [tv['tv_code'] for tv in data['unassigned_tvs']] == [code]
        assert data['unassigned_tvs'][0]['connected_since']
        sio.disconnect()
        assert _health(authenticated_client)['unassigned_tvs'] == []

    def test_join_tv_with_unknown_code_is_not_a_tv(self, app):
        viewer = socketio.test_client(app, flask_test_client=app.test_client())
        viewer.emit('join_tv', {'code': 'NOPE99'})
        assert presence.counts() == {'tv': 0, 'controller': 0, 'viewer': 1}

    def test_activity_is_stamped_by_realtime_helpers(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament()
            mid = Match.query.filter_by(tournament_id=tid, is_current=True).first().id
        assert tid not in presence.last_activity()
        assert _card(_health(authenticated_client), tid)['last_activity_age_s'] is None
        _, ipad = _ipad(app, tid)
        ipad.emit('update_score', {'match_id': mid, 'team1_score': 2, 'team2_score': 0})
        assert tid in presence.last_activity()
        assert _card(_health(authenticated_client), tid)['last_activity_age_s'] == 0

    def test_countdown_and_display_changes_are_activity(self, app, authenticated_client):
        with app.app_context():
            t1, t2 = _tournament('One'), _tournament('Two')
        _, ipad = _ipad(app, t1)
        ipad.emit('start_countdown', {'tournament_id': t1})
        assert set(presence.last_activity()) == {t1}
        r = authenticated_client.post('/api/display/mode', json={'tournament_id': t2, 'mode': 'bracket'})
        assert r.status_code == 200
        assert set(presence.last_activity()) == {t1, t2}

    def test_create_app_starts_empty(self, app):
        from app import create_app
        from tests.conftest import TestConfig
        socketio.test_client(app, flask_test_client=app.test_client())
        assert presence.counts()['viewer'] == 1
        create_app(TestConfig)
        assert presence.connections() == []


# ---------------------------------------------------------------- /api/health

class TestHealthApi:
    def test_anonymous_is_refused(self, client):
        r = client.get('/api/health')
        assert r.status_code == 401
        assert 'tournaments' not in (r.get_json() or {})

    def test_tv_session_is_refused(self, app):
        with app.app_context():
            tid = _tournament()
        tv = app.test_client()
        tv.get(f'/display/live/{tid}')
        with tv.session_transaction() as sess:
            assert sess.get('tv_session_id')
        assert tv.get('/api/health').status_code == 401
        assert tv.get('/admin/health').status_code == 302

    def test_shape(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Main Arena')
            current = Match.query.filter_by(tournament_id=tid, is_current=True).first()
            current.team1_score, current.team2_score = 3, 1
            db.session.add(DisplayState(tournament_id=tid, mode='scoreboard', theme='neon-blue'))
            db.session.commit()
            mid, t1, t2 = current.id, current.team1.name, current.team2.name
        _ipad(app, tid)
        screen = Screen(app, tid)

        data = _health(authenticated_client)
        assert set(data) >= {'server', 'tournaments', 'unassigned_tvs', 'recent_audit', 'warnings', 'status'}
        server = data['server']
        assert set(server) >= {'async_mode', 'realtime_ok', 'uptime_s', 'pid', 'db_ok', 'db_latency_ms', 'version'}
        assert server['async_mode'] == 'threading'
        assert server['db_ok'] is True and server['db_latency_ms'] >= 0
        assert isinstance(server['pid'], int) and server['uptime_s'] >= 0

        card = _card(data, tid)
        assert card['name'] == 'Main Arena'
        assert card['format'] == 'single_elimination'
        assert card['current_match'] == {
            'id': mid, 'team1': {'id': card['current_match']['team1']['id'], 'name': t1},
            'team2': {'id': card['current_match']['team2']['id'], 'name': t2},
            'team1_score': 3, 'team2_score': 1, 'round_label': 'Round 1'}
        assert card['display'] == {'mode': 'scoreboard', 'shows': 'scoreboard', 'theme': 'neon-blue'}
        assert card['clock'] is None
        assert [m['tv_code'] for m in card['monitors']] == [screen.code]
        assert card['monitors'][0]['connected_since']
        assert card['controllers'] == 1
        assert card['warnings'] == []
        assert card['status'] == 'green'
        assert data['unassigned_tvs'] == []
        r = authenticated_client.get('/api/health')
        assert r.headers['Cache-Control'] == 'no-store'

    def test_only_running_tournaments_are_listed(self, app, authenticated_client):
        with app.app_context():
            running = _tournament('Running')
            not_started = _tournament('Signup', start=False)
            # a current match without the in_progress status still counts
            manual = _tournament('Manual')
            db.session.get(Tournament, manual).status = 'registration'
            db.session.commit()
        ids = [t['id'] for t in _health(authenticated_client)['tournaments']]
        assert ids == [running, manual]
        assert not_started not in ids

    def test_tv_following_a_tournament_that_is_not_running(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Later', start=False)
        screen = Screen(app, tid)
        data = _health(authenticated_client)
        assert data['tournaments'] == []
        assert [(tv['tv_code'], tv['tournament_id']) for tv in data['other_tvs']] == [(screen.code, tid)]

    def test_warnings(self, app, authenticated_client):
        with app.app_context():
            dark = _tournament('Dark Arena')
            lit = _tournament('Lit Arena')
            # a screen that was on Lit Arena a minute ago and is gone now
            gone = TVSession(code='GONE42', tournament_id=lit, last_seen=utc_now() - timedelta(minutes=1))
            stale = TVSession(code='OLD001', tournament_id=lit, last_seen=utc_now() - timedelta(hours=2))
            loose = TVSession(code='LOOSE1', last_seen=utc_now())
            dark_tv = TVSession(code='DARK01', tournament_id=dark, last_seen=utc_now() - timedelta(minutes=2))
            db.session.add_all([gone, stale, loose, dark_tv])
            db.session.commit()
        Screen(app, lit)
        _ipad(app, lit)

        data = _health(authenticated_client)
        assert any(w.startswith('Real-time is running in fallback (threading) mode') for w in data['warnings'])
        assert 'Dark Arena is running but no TV is connected' in data['warnings']
        dark_card, lit_card = _card(data, dark), _card(data, lit)
        assert dark_card['status'] == 'red'
        assert 'Dark Arena is running but no TV is connected' in dark_card['warnings']
        assert 'Dark Arena has no iPad or admin page connected' in dark_card['warnings']
        dark_msg = ('Dark Arena: TV DARK01 disconnected in the last 15 min. '
                    'Check its power and Wi-Fi, or ignore this if it was closed on purpose')
        assert dark_msg in dark_card['warnings'] and dark_msg in data['warnings']
        # Lit Arena's own screen is up: a dropped extra screen is a note, not an alarm
        gone_msg = ('Lit Arena: TV GONE42 disconnected in the last 15 min. '
                    'Check its power and Wi-Fi, or ignore this if it was closed on purpose')
        assert lit_card['warnings'] == [] and lit_card['notes'] == [gone_msg]
        assert lit_card['status'] == 'green'
        assert gone_msg not in data['warnings']
        # A screen that never followed a tournament (pairing page) is no alarm
        assert not any('LOOSE1' in w for w in data['warnings'])
        assert not any('OLD001' in w for w in data['warnings'])
        assert data['status'] == 'red'

    def test_no_current_match_warning(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Paused')
            Match.query.filter_by(tournament_id=tid).update({'is_current': False})
            db.session.commit()
        Screen(app, tid)
        _ipad(app, tid)
        card = _card(_health(authenticated_client), tid)
        assert card['current_match'] is None
        assert card['warnings'] == ['Paused has no current match']
        assert card['status'] == 'amber'

    def test_realtime_ok_in_gevent_or_debug(self, app, authenticated_client, monkeypatch):
        monkeypatch.setattr(socketio, 'async_mode', 'gevent')
        data = _health(authenticated_client)
        assert data['server']['realtime_ok'] is True
        assert data['warnings'] == [] and data['status'] == 'green'
        monkeypatch.setattr(socketio, 'async_mode', 'threading')
        monkeypatch.setattr(app, 'debug', True)
        assert _health(authenticated_client)['server']['realtime_ok'] is True

    def test_clock(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament()
        _, ipad = _ipad(app, tid)
        ipad.emit('start_countdown', {'tournament_id': tid, 'timer_duration': 120})
        assert _card(_health(authenticated_client), tid)['clock'] == {
            'duration_s': 120, 'remaining_s': 120, 'state': 'starting'}
        with app.app_context():
            state = DisplayState.query.filter_by(tournament_id=tid).one()
            state.timer_started_at = utc_now() - timedelta(seconds=30)
            db.session.commit()
        clock = _card(_health(authenticated_client), tid)['clock']
        assert clock['state'] == 'running' and 89 <= clock['remaining_s'] <= 90
        with app.app_context():
            state = DisplayState.query.filter_by(tournament_id=tid).one()
            state.timer_started_at = utc_now() - timedelta(seconds=500)
            db.session.commit()
        assert _card(_health(authenticated_client), tid)['clock'] == {
            'duration_s': 120, 'remaining_s': 0, 'state': 'ended'}

    def test_does_not_create_display_state(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament()
        assert _card(_health(authenticated_client), tid)['display'] == {'mode': 'waiting', 'shows': 'waiting', 'theme': 'dark-orange'}
        with app.app_context():
            assert DisplayState.query.count() == 0

    def test_recent_audit(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Audited')
            for i in range(12):
                db.session.add(AuditLog(actor='testadmin', source='admin', action='match.complete',
                                        tournament_id=tid, summary=f'entry {i}'))
            db.session.add(AuditLog(actor='api:robot', source='external_api', action='match.complete',
                                    tournament_id=987654, summary='<b>gone</b>'))
            db.session.commit()
        rows = _health(authenticated_client)['recent_audit']
        assert len(rows) == 10
        assert rows[0]['summary'] == '<b>gone</b>'
        assert rows[0]['tournament_name'] is None and rows[0]['tournament_id'] == 987654
        assert [r['summary'] for r in rows[1:]] == [f'entry {i}' for i in range(11, 2, -1)]
        assert rows[1]['tournament_name'] == 'Audited'
        assert set(rows[1]) >= {'created_at', 'age_s', 'actor', 'source', 'action', 'match_id'}
        assert 'details' not in rows[1]

    def test_query_count_is_bounded(self, app, authenticated_client):
        """Polled every few seconds: a fixed handful of queries, however many
        tournaments and screens (no query per tournament, match or TV)."""
        with app.app_context():
            ids = [_tournament(f'Arena {i}', teams=6) for i in range(3)]
            for i in range(4):
                db.session.add(TVSession(code=f'IDLE0{i}', tournament_id=ids[0], last_seen=utc_now()))
            for i in range(15):
                db.session.add(AuditLog(actor='x', action='match.score', tournament_id=ids[i % 3]))
            db.session.add(AuditLog(actor='x', action='tournament.delete', tournament_id=55555))
            db.session.commit()
        for tid in ids:
            Screen(app, tid)
            Screen(app, tid)
            _ipad(app, tid)

        def count_queries():
            statements = []

            def listener(conn, cursor, statement, *args):
                statements.append(statement)
            with app.app_context():
                engine = db.engine
            event.listen(engine, 'before_cursor_execute', listener)
            try:
                data = _health(authenticated_client)
            finally:
                event.remove(engine, 'before_cursor_execute', listener)
            return data, statements

        data, statements = count_queries()
        assert len(data['tournaments']) == 3
        assert all(len(t['monitors']) == 2 for t in data['tournaments'])
        # 9 for the health data + 1: every request re-checks the login (auth.session_admin)
        # + 1: the iPads' logins are checked (health.end_stale_controllers)
        assert len(statements) <= 11, '\n'.join(statements)

        # Three more running tournaments with screens: the same number of queries
        with app.app_context():
            more = [_tournament(f'Extra {i}', teams=8) for i in range(3)]
        for tid in more:
            Screen(app, tid)
        data, more_statements = count_queries()
        assert len(data['tournaments']) == 6
        assert len(more_statements) == len(statements)

    def test_database_failure_is_reported(self, app, authenticated_client, monkeypatch):
        import app.health as health
        monkeypatch.setattr(health, 'db_check', lambda: (False, None))
        data = _health(authenticated_client)
        assert data['server']['db_ok'] is False
        assert data['server']['db_latency_ms'] is None
        assert 'Database check failed' in data['warnings']
        assert data['status'] == 'red'
        assert data['tournaments'] == []

    def test_db_check_failure_returns_false(self, app, monkeypatch):
        from sqlalchemy.exc import OperationalError
        import app.health as health

        def boom(*args, **kwargs):
            raise OperationalError('SELECT 1', {}, Exception('database is down'))
        with app.test_request_context():
            monkeypatch.setattr(db.session, 'execute', boom)
            assert health.db_check() == (False, None)

    def test_version_from_environment(self, authenticated_client, monkeypatch):
        monkeypatch.setenv('SOURCE_VERSION', 'abc1234')
        assert _health(authenticated_client)['server']['version'] == 'abc1234'
        monkeypatch.delenv('SOURCE_VERSION')
        monkeypatch.setenv('HEROKU_RELEASE_VERSION', 'v42')
        assert _health(authenticated_client)['server']['version'] == 'v42'


# ---------------------------------------------------------------- /ext/v1/health

class TestExternalHealth:
    def test_ok_keeps_the_shape_and_adds_db(self, client):
        r = client.get('/ext/v1/health')
        assert r.status_code == 200
        assert r.get_json() == {'status': 'ok', 'version': '1.0',
                                'api': 'RobotUprising Scoreboard External API', 'db': 'ok'}

    def test_503_when_the_database_fails(self, app, client, monkeypatch):
        from sqlalchemy.exc import OperationalError

        def boom(*args, **kwargs):
            raise OperationalError('SELECT 1', {}, Exception('database is down'))
        monkeypatch.setattr(db.session, 'execute', boom)
        r = client.get('/ext/v1/health')
        assert r.status_code == 503
        body = r.get_json()
        assert body['status'] == 'error'
        assert body['db'] == 'error'
        assert 'down' not in json.dumps(body)  # no internal error text


# ---------------------------------------------------------------- page

class TestHealthPage:
    def test_requires_login(self, client):
        r = client.get('/admin/health')
        assert r.status_code == 302
        assert '/login' in r.headers['Location']

    def test_renders(self, authenticated_client):
        r = authenticated_client.get('/admin/health')
        assert r.status_code == 200
        html = r.get_data(as_text=True)
        config = json.loads(PAGE_CONFIG_RE.search(html).group(1))
        assert config['apiUrl'] == '/api/health'
        assert config['auditUrl'] == '/admin/audit'
        assert config['tournamentUrlPrefix'] == '/admin/tournaments/'
        assert config['pollMs'] == 3000
        assert '/static/js/health.js?v=' in html
        for element_id in ('health-banner', 'warnings-list', 'tournament-cards', 'unassigned-tvs',
                           'audit-rows', 'updated-at', 'connection-lost', 'connection-text'):
            assert f'id="{element_id}"' in html
        assert 'href="/admin/audit"' in html

    def test_nav_has_health_for_admins_only(self, client, authenticated_client):
        assert 'href="/admin/health"' in authenticated_client.get('/admin/').get_data(as_text=True)
        assert 'href="/admin/health"' not in client.get('/login').get_data(as_text=True)

    def test_script_never_uses_inner_html(self):
        source = (ROOT / 'app' / 'static' / 'js' / 'health.js').read_text()
        assert 'innerHTML' not in source
        assert 'insertAdjacentHTML' not in source


def _run_health_js(tmp_path, response, steps=()):
    scenario = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    scenario.write_text(json.dumps({
        'pageConfig': {'apiUrl': '/api/health', 'auditUrl': '/admin/audit',
                       'tournamentUrlPrefix': '/admin/tournaments/', 'pollMs': 3000},
        'responses': {'/api/health': response},
        'steps': list(steps),
    }))
    result = subprocess.run([NODE, str(HARNESS), str(ROOT / 'app' / 'static' / 'js' / 'health.js'),
                             str(scenario)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@needs_node
class TestHealthScript:
    def test_renders_live_data_as_text(self, app, authenticated_client, tmp_path):
        evil = '<img src=x onerror=alert(1)>'
        with app.app_context():
            tid = _tournament(evil[:20])
            db.session.add(AuditLog(actor='<b>me</b>', action='match.complete', tournament_id=tid,
                                    summary='<script>x</script>'))
            db.session.commit()
        Screen(app, tid)
        data = _health(authenticated_client)
        out = _run_health_js(tmp_path, data)

        assert [f['url'] for f in out['fetches']] == ['/api/health']
        texts = [e['text'] for e in out['created']]
        assert evil[:20] in texts
        assert '<script>x</script>' in texts
        assert '<b>me</b>' in texts
        assert all(e['html'] == '' for e in out['created'])
        assert out['elements']['connection-text']['text'] == 'Live'
        assert 'conn-live' in out['elements']['connection-state']['classes']
        assert 'd-none' in out['elements']['connection-lost']['classes']
        assert out['elements']['updated-at']['text'].startswith('updated ')
        assert out['elements']['banner-title']['text'].endswith('need attention')
        assert 'alert-danger' in out['elements']['health-banner']['classes']
        assert any(t.startswith('Real-time is running in fallback (threading) mode') for t in texts)
        # the tournament card's status and links
        assert 'hc-card status-amber' in [e['className'] for e in out['created']]
        hrefs = [e['href'] for e in out['created'] if e['href']]
        assert f'/admin/audit?tournament_id={tid}' in hrefs
        assert f'/admin/tournaments/{tid}' in hrefs
        assert out['alerts'] == [] and not out['reloaded']

    def test_all_green(self, tmp_path):
        data = {'status': 'green', 'warnings': [], 'server': {'realtime_ok': True, 'db_ok': True},
                'tournaments': [], 'unassigned_tvs': [], 'other_tvs': [], 'recent_audit': []}
        out = _run_health_js(tmp_path, data)
        assert out['elements']['banner-title']['text'] == 'All systems normal'
        assert 'alert-success' in out['elements']['health-banner']['classes']
        assert 'No tournament is running.' in [e['text'] for e in out['created']]

    def test_connection_lost(self, tmp_path):
        out = _run_health_js(tmp_path, {'__status': 502})
        assert 'd-none' not in out['elements']['connection-lost']['classes']
        assert out['elements']['connection-lost-text']['text'].startswith('Connection lost')
        assert 'conn-lost' in out['elements']['connection-state']['classes']
        assert 'stale' in out['elements']['health-content']['classes']
        assert out['elements']['updated-at']['text'] == 'never updated'
        assert out['alerts'] == [] and not out['reloaded']

    def test_logged_out(self, tmp_path):
        out = _run_health_js(tmp_path, {'__status': 401, 'error': 'Authentication required'})
        assert 'conn-logged-out' in out['elements']['connection-state']['classes']
        assert 'd-none' not in out['elements']['login-link']['classes']
        assert out['elements']['connection-lost-text']['text'].startswith('Logged out')


# ---------------------------------------------------------------- review regressions

class TestTournamentPhases:
    def test_finished_tournament_is_grey_without_warnings(self, app, authenticated_client):
        from app.brackets import complete_match_with_winner
        with app.app_context():
            tid = _tournament('Finished', teams=2)
            m = Match.query.filter_by(tournament_id=tid).one()
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            # The last result marks the tournament completed (undo reopens it)
            assert db.session.get(Tournament, tid).status == 'completed'
        data = _health(authenticated_client)
        card = next((t for t in data['tournaments'] if t['id'] == tid), None)
        if card is not None:
            assert (card['phase'], card['status'], card['warnings']) == ('finished', 'done', [])
        assert not any('Finished' in w for w in data['warnings'])
        assert not any(t['status'] == 'red' for t in data['tournaments'])

    def test_ready_tournament_nobody_on_is_not_started(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Later')
            db.session.get(Tournament, tid).status = 'ready'
            db.session.commit()
        card = _card(_health(authenticated_client), tid)
        assert (card['phase'], card['status'], card['warnings']) == ('not_started', 'idle', [])
        assert card['current_match'] is not None

    def test_ready_tournament_being_played_is_running(self, app, authenticated_client):
        """Closed-registration tournaments stay 'ready' while they are played."""
        with app.app_context():
            tid = _tournament('Closed')
            db.session.get(Tournament, tid).status = 'ready'
            db.session.commit()
        _ipad(app, tid)
        card = _card(_health(authenticated_client), tid)
        assert card['phase'] == 'running' and card['status'] == 'red'
        assert 'Closed is running but no TV is connected' in card['warnings']

    def test_running_cards_come_first(self, app, authenticated_client):
        from app.brackets import complete_match_with_winner
        with app.app_context():
            done = _tournament('Done', teams=2)
            m = Match.query.filter_by(tournament_id=done).one()
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            live = _tournament('Live')
        ids = [t['id'] for t in _health(authenticated_client)['tournaments']]
        assert live in ids and (done not in ids or ids.index(live) < ids.index(done))


class TestOnlyRealMonitorsCount:
    def test_phone_on_a_public_page_is_not_a_tv(self, app, authenticated_client):
        """A phone that once opened /display/live/A, now on B's public bracket."""
        with app.app_context():
            a, b = _tournament('Alpha'), _tournament('Bravo')
        phone = app.test_client()
        phone.get(f'/display/live/{a}')
        sio = socketio.test_client(app, flask_test_client=phone)
        sio.emit('join_tournament', {'tournament_id': b})  # like bracket.html
        data = _health(authenticated_client)
        assert _card(data, b)['monitors'] == [] and _card(data, b)['status'] == 'red'
        assert presence.counts() == {'tv': 0, 'controller': 0, 'viewer': 1}

    def test_bracket_iframe_inside_the_tv_is_not_a_second_tv(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament()
        screen = Screen(app, tid)
        iframe = socketio.test_client(app, flask_test_client=screen.client)
        iframe.emit('join_tournament', {'tournament_id': tid})  # bracket.html: no join_tv
        assert presence.counts()['tv'] == 1
        assert _health(authenticated_client)['server']['connections']['tv'] == 1


@needs_node
class TestHealthScriptRecovers:
    def test_hanging_request_is_abandoned_and_polling_continues(self, tmp_path):
        out = _run_health_js(tmp_path, {'__hang': True}, steps=[['timers']])
        assert 'd-none' not in out['elements']['connection-lost']['classes']
        assert 'no answer in 5s' in out['elements']['connection-lost-text']['text']
        assert 'conn-lost' in out['elements']['connection-state']['classes']

    def test_script_has_a_fetch_timeout_and_a_first_poll_deadline(self):
        source = (ROOT / 'app' / 'static' / 'js' / 'health.js').read_text()
        assert 'AbortController' in source and 'FETCH_TIMEOUT_MS' in source
        assert "connection === 'connecting' && Date.now() - pageStartedAt > STALE_MS" in source


def test_health_page_alert_and_headers_are_readable(authenticated_client):
    html = authenticated_client.get('/admin/health').get_data(as_text=True)
    assert '#connection-lost span' in html and '#58151c' in html
    assert '.card-header { color: var(--ru-light); }' in html


def test_audit_filter_placeholder_is_readable(authenticated_client):
    html = authenticated_client.get('/admin/audit').get_data(as_text=True)
    assert '.form-control::placeholder { color: var(--ru-muted)' in html

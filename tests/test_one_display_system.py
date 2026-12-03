"""
One display system: a tournament's DisplayState is the only thing that decides
what its screens show. A TVSession is only a device record (code, which
tournament it follows, last seen); /api/tv/<code>/control only assigns a
screen to a tournament and sends it to the live page.

The browser side is checked by running the real app/static/js/live.js and
ipad.js in Node (tests/js/page_harness.js) and feeding them the Socket.IO
events the server actually sent.
"""
import json
import pathlib
import re
import shutil
import subprocess
from datetime import timedelta

import pytest

from app import db, socketio
from app.brackets import generate_bracket
from app.models import DisplayState, Team, Tournament, TVSession, utc_now

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
PAGE_CONFIG_RE = re.compile(r'<script id="page-config" type="application/json">(.*?)</script>', re.S)


def _tournament(name='T'):
    t = Tournament(name=name, format='single_elimination')
    db.session.add(t)
    db.session.commit()
    return t.id


def _page_config(flask_client, url):
    html = flask_client.get(url).get_data(as_text=True)
    return json.loads(PAGE_CONFIG_RE.search(html).group(1))


class Screen:
    """A TV browser showing /display/live/<tid>, with its Socket.IO connection
    joined to the same rooms live.js joins."""

    def __init__(self, app, tid):
        self.client = app.test_client()
        self.tid = tid
        self.config = _page_config(self.client, f'/display/live/{tid}')
        self.code = self.config['tvCode']
        self.sio = socketio.test_client(app, flask_test_client=self.client)
        self.sio.emit('join_tournament', {'tournament_id': tid})
        self.sio.emit('join_tv', {'code': self.code})
        self.initial_state = self.client.get(f'/api/display/state?tournament_id={tid}').get_json()
        self.sio.get_received()  # start clean
        self.received = []

    def collect(self):
        self.received += [(e['name'], e['args'][0] if e['args'] else None) for e in self.sio.get_received()]
        return self.received

    def events(self, name):
        return [payload for n, payload in self.collect() if n == name]


def run_page(tmp_path, script, page_config, steps, responses=None):
    scenario = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    scenario.write_text(json.dumps({'pageConfig': page_config, 'responses': responses or {}, 'steps': steps}))
    result = subprocess.run([NODE, str(HARNESS), str(ROOT / 'app' / 'static' / 'js' / script), str(scenario)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def show_on_tv(tmp_path, screen, extra_steps=()):
    """What live.js on this screen shows after the events it received."""
    steps = [['event', name, payload] for name, payload in screen.collect()] + list(extra_steps)
    return run_page(tmp_path, 'live.js', screen.config, steps,
                    responses={'/api/display/state': screen.initial_state, '/api/tv/': {'success': True}})


# ------------------------------------------------------------- model

class TestTVSessionIsADeviceRecord:
    def test_no_display_fields_on_the_model(self):
        columns = set(TVSession.__table__.columns.keys())
        assert columns == {'id', 'code', 'tournament_id', 'created_at', 'last_seen', 'is_active'}

    def test_to_dict(self, app):
        with app.app_context():
            tid = _tournament('Main')
            fresh = TVSession(code='ONLINE', tournament_id=tid, last_seen=utc_now())
            stale = TVSession(code='STALE2', last_seen=utc_now() - timedelta(minutes=5))
            db.session.add_all([fresh, stale])
            db.session.commit()
            d = fresh.to_dict()
            assert set(d) == {'id', 'code', 'tournament_id', 'tournament_name', 'last_seen', 'is_active', 'online'}
            assert d['tournament_name'] == 'Main' and d['online'] is True
            assert stale.to_dict()['online'] is False and stale.to_dict()['tournament_name'] is None


# ------------------------------------------------------------- control endpoint

class TestControlIsDeviceCommandsOnly:
    def test_anonymous_control_is_refused(self, app, client):
        with app.app_context():
            tid = _tournament()
            db.session.add(TVSession(code='ANONTV'))
            db.session.commit()
        r = client.post('/api/tv/ANONTV/control', json={'tournament_id': tid})
        assert r.status_code in (302, 401)
        if r.status_code == 302:
            assert '/login' in r.headers['Location']
        with app.app_context():
            assert TVSession.query.filter_by(code='ANONTV').one().tournament_id is None

    def test_unknown_tournament_is_404(self, app, authenticated_client):
        with app.app_context():
            db.session.add(TVSession(code='TVNOTT'))
            db.session.commit()
        assert authenticated_client.post('/api/tv/TVNOTT/control', json={'tournament_id': 99999}).status_code == 404
        assert authenticated_client.post('/api/tv/TVNOTT/control', json={'tournament_id': 'abc'}).status_code == 400
        assert authenticated_client.post('/api/tv/NOSUCH/control', json={}).status_code == 404

    def test_assigns_tournament_and_redirects(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament()
        landing = app.test_client()
        landing.get('/display/')  # the unassigned landing page creates the session
        with app.app_context():
            tv = TVSession.query.one()
            code = tv.code
            assert tv.tournament_id is None
        sio = socketio.test_client(app, flask_test_client=landing)
        sio.emit('join_tv', {'code': code})
        sio.get_received()

        r = authenticated_client.post(f'/api/tv/{code}/control',
                                      json={'connected': True, 'tournament_id': tid, 'redirect_to_live': True})
        assert r.status_code == 200
        assert r.get_json()['tv_session']['tournament_id'] == tid
        assert 'mode' not in r.get_json()['tv_session']
        with app.app_context():
            assert TVSession.query.filter_by(code=code).one().tournament_id == tid

        received = {e['name']: e['args'][0] for e in sio.get_received()}
        assert received['redirect_to_live'] == {'code': code, 'url': f'/display/live/{tid}', 'tournament_id': tid}
        # display/index.html redirects on this (it needs tournament_id); no display fields
        assert received['tv_control'] == {'code': code, 'tournament_id': tid}

    def test_display_fields_in_the_body_are_ignored(self, app, authenticated_client):
        """An iPad page loaded before the deploy still sends mode/custom_message."""
        with app.app_context():
            tid = _tournament()
            db.session.add(TVSession(code='OLDIPD', tournament_id=tid))
            db.session.commit()
            before = DisplayState.for_tournament(tid).to_dict()
        r = authenticated_client.post('/api/tv/OLDIPD/control', json={
            'mode': 'message', 'custom_message': 'HIJACK', 'winner_team_id': 1, 'show_players': False,
            'tournament_id': tid})
        assert r.status_code == 200
        with app.app_context():
            after = DisplayState.for_tournament(tid).to_dict()
        for key in ('mode', 'custom_message', 'winner_team_id', 'show_players'):
            assert after[key] == before[key]


# ------------------------------------------------------------- what screens show

@needs_node
class TestScreensFollowTheirTournament:
    def test_per_tv_control_cannot_change_what_is_displayed(self, app, authenticated_client, tmp_path):
        with app.app_context():
            a, b = _tournament('A'), _tournament('B')
        tv_a, tv_b = Screen(app, a), Screen(app, b)

        authenticated_client.post('/api/display/mode', json={'mode': 'message', 'custom_message': 'Hello A',
                                                             'tournament_id': a})
        # Per-TV display commands (what the old iPad sent) do nothing to the screen
        for tv, tid in ((tv_b, b), (tv_a, a)):
            r = authenticated_client.post(f'/api/tv/{tv.code}/control', json={
                'mode': 'message', 'custom_message': 'HIJACK', 'tournament_id': tid})
            assert r.status_code == 200
        authenticated_client.post('/api/display/mode', json={'mode': 'bracket', 'tournament_id': b})

        for tv in (tv_a, tv_b):
            assert 'HIJACK' not in json.dumps(tv.collect())
            assert all(set(p) == {'code', 'tournament_id'} for p in tv.events('tv_control'))

        shown_a = show_on_tv(tmp_path, tv_a)
        assert shown_a['activeViews'] == ['view-message']
        assert shown_a['elements']['message-text']['text'] == 'Hello A'
        shown_b = show_on_tv(tmp_path, tv_b)
        assert shown_b['activeViews'] == ['view-bracket']
        assert shown_b['elements'].get('message-text', {}).get('text', '') == ''

    def test_a_tv_control_event_with_display_fields_is_ignored(self, app, tmp_path):
        """Even a tv_control event carrying display fields (old server) only
        marks the screen as paired."""
        with app.app_context():
            a = _tournament()
        tv = Screen(app, a)
        shown = show_on_tv(tmp_path, tv, [['event', 'tv_control', {
            'code': tv.code, 'mode': 'message', 'custom_message': 'HIJACK', 'tournament_id': a}]])
        assert shown['activeViews'] == ['view-waiting']
        assert shown['elements'].get('message-text', {}).get('text', '') == ''
        assert 'connected' in shown['elements']['tv-pairing-badge']['classes']

    def test_two_tvs_two_tournaments_each_show_their_own(self, app, authenticated_client, tmp_path):
        with app.app_context():
            a, b = _tournament('A'), _tournament('B')
        tv_a, tv_b = Screen(app, a), Screen(app, b)
        authenticated_client.post('/api/display/mode', json={'mode': 'message', 'custom_message': 'For A',
                                                             'tournament_id': a})
        authenticated_client.post('/api/display/mode', json={'mode': 'message', 'custom_message': 'For B',
                                                             'tournament_id': b})
        # Every display_update says which tournament it is for
        assert [u['tournament_id'] for u in tv_a.events('display_update')] == [a, b]

        # A display_update without a tournament (no such sender any more) is ignored too
        stray = [['event', 'display_update', {'mode': 'message', 'custom_message': 'stray'}]]
        assert show_on_tv(tmp_path, tv_a, stray)['elements']['message-text']['text'] == 'For A'
        assert show_on_tv(tmp_path, tv_b, stray)['elements']['message-text']['text'] == 'For B'

    def test_reassigned_live_screen_follows_its_new_tournament(self, app, authenticated_client, tmp_path):
        with app.app_context():
            a, b = _tournament('A'), _tournament('B')
        tv = Screen(app, a)
        # Discover/add from this tournament's iPad: no reload
        authenticated_client.post(f'/api/tv/{tv.code}/control', json={'tournament_id': a, 'redirect_to_live': True})
        assert show_on_tv(tmp_path, tv)['location'] == ''
        # Assigned to another tournament: refused until the operator confirms
        # the move (force), then the screen goes there
        r = authenticated_client.post(f'/api/tv/{tv.code}/control', json={'tournament_id': b, 'redirect_to_live': True})
        assert r.status_code == 409 and r.get_json()['code'] == 'tv_in_use'
        authenticated_client.post(f'/api/tv/{tv.code}/control',
                                  json={'tournament_id': b, 'redirect_to_live': True, 'force': True})
        assert show_on_tv(tmp_path, tv)['location'] == f'/display/live/{b}'


@needs_node
class TestIpadWithoutPairedTVs:
    def test_display_changes_work_with_zero_tvs(self, app, authenticated_client, tmp_path):
        with app.app_context():
            tid = _tournament()
            ids = []
            for i in range(4):
                team = Team(name=f'Z{i}', player1='a', player2='b', tournament_id=tid)
                db.session.add(team)
                db.session.commit()
                ids.append(team.id)
            generate_bracket(tid, 'single_elimination', ids)
            assert TVSession.query.count() == 0
        config = _page_config(authenticated_client, f'/input/tournament/{tid}/ipad')
        assert config['serverTVCode'] == ''
        tv = Screen(app, tid)  # a screen following the tournament, never paired

        page = run_page(tmp_path, 'ipad.js', config, [
            ['call', 'setMode', ['bracket']],
            ['set', 'custom-message', 'Back in 5'],
            ['call', 'sendMessage', []],
            ['call', 'setTheme', ['neon']],
            ['call', 'startCountdown', []],
        ], responses={'/api/display/state': {'mode': 'waiting', 'theme': 'dark-orange'},
                      '/api/display/theme': {'success': True}, '/api/tv/sessions': [],
                      '/api/display/mode': {}})
        assert page['alerts'] == []
        assert not [f for f in page['fetches'] if '/control' in f['url']]
        sent = [f for f in page['fetches'] if f['method'] == 'POST' and f['url'].startswith('/api/display/')]
        # Start is one socket event: the server sets the countdown mode itself
        assert [(f['url'], f['body'].get('mode')) for f in sent] == [
            ('/api/display/mode', 'bracket'), ('/api/display/mode', 'message'),
            ('/api/display/theme', None)]
        assert all(f['body']['tournament_id'] == tid for f in sent)
        starts = [payload for name, payload in page['emits'] if name == 'start_countdown']
        assert len(starts) == 1 and starts[0]['tournament_id'] == tid

        # Replay the iPad's requests: they all succeed and reach the screen
        for f in sent:
            assert authenticated_client.post(f['url'], json=f['body']).status_code == 200, f
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        assert ipad.emit('start_countdown', starts[0], callback=True)['ok'] is True
        modes = [u['mode'] for u in tv.events('display_update')]
        assert modes == ['bracket', 'message', 'countdown']
        assert [t['theme'] for t in tv.events('theme_change')] == ['neon']
        with app.app_context():
            state = DisplayState.for_tournament(tid)
            assert (state.mode, state.custom_message, state.theme) == ('countdown', 'Back in 5', 'neon')


@needs_node
class TestPairingBadge:
    def test_assigned_tv_badge_hides_when_the_ipad_is_used(self, app, authenticated_client, tmp_path):
        """Regression: a screen assigned from the landing page reloads into the
        live page and never gets tv_control again; the iPad's controller_ping
        (on load and on every mode/message/theme press) must hide its badge,
        and only for the screens that iPad has, not other tournaments'."""
        with app.app_context():
            a, b = _tournament('A'), _tournament('B')
        # The TV opens the landing page and is assigned (iPad "Add TV")
        landing = app.test_client()
        landing.get('/display/')
        with app.app_context():
            code = TVSession.query.one().code
        authenticated_client.post(f'/api/tv/{code}/control', json={'tournament_id': a, 'redirect_to_live': True})

        # ... then reloads into /display/live/<a> (same browser, same code)
        tv = Screen.__new__(Screen)
        tv.client, tv.tid, tv.received = landing, a, []
        tv.config = _page_config(landing, f'/display/live/{a}')
        tv.code = tv.config['tvCode']
        assert tv.code == code
        tv.sio = socketio.test_client(app, flask_test_client=landing)
        tv.sio.emit('join_tournament', {'tournament_id': a})
        tv.sio.emit('join_tv', {'code': code})
        tv.initial_state = landing.get(f'/api/display/state?tournament_id={a}').get_json()
        tv.sio.get_received()
        other = Screen(app, b)
        def badge(shown):
            return shown['elements'].get('tv-pairing-badge', {'classes': []})['classes']

        assert 'connected' not in badge(show_on_tv(tmp_path, tv))

        # The iPad (code in its list) presses a mode button
        config = _page_config(authenticated_client, f'/input/tournament/{a}/ipad')
        with app.app_context():
            tv_dict = TVSession.query.filter_by(code=code).one().to_dict()
        page = run_page(tmp_path, 'ipad.js', config, [
            ['call', 'setMode', ['bracket']],
            ['set', 'custom-message', 'Hi'],
            ['call', 'sendMessage', []],
            ['call', 'setTheme', ['neon']],
        ], responses={'/api/display/state': {'mode': 'waiting', 'theme': 'dark-orange'},
                      '/api/display/theme': {'success': True}, '/api/tv/sessions': [tv_dict],
                      '/api/tv/validate': {'inactive': []}, '/api/display/mode': {}})
        pings = [p for name, p in page['emits'] if name == 'controller_ping']
        assert pings == [{'code': code}] * 4  # page load + each of the three presses

        # An anonymous socket cannot fake it
        anon = socketio.test_client(app, flask_test_client=app.test_client())
        anon.emit('controller_ping', {'code': code})
        assert not tv.events('controller_connected')

        ipad_sio = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad_sio.emit('controller_ping', pings[-1])
        ipad_sio.emit('controller_ping', {'code': 'NOSUCH'})
        connected = tv.events('controller_connected')
        assert connected and all(p['code'] == code and 'mode' not in p for p in connected)
        assert not other.events('controller_connected')

        shown = show_on_tv(tmp_path, tv)
        assert 'connected' in badge(shown)
        assert shown['activeViews'] == ['view-waiting']  # nothing about what is shown changed
        assert 'connected' not in badge(show_on_tv(tmp_path, other))


# ------------------------------------------------------------- tournament_id is required

class TestDisplayEndpointsNeedATournament:
    def test_missing_or_invalid_tournament_is_400(self, app, authenticated_client):
        with app.app_context():
            _tournament()
        for body in ({}, {'tournament_id': None}, {'tournament_id': 'abc'}):
            assert authenticated_client.post('/api/display/mode', json={'mode': 'bracket', **body}) \
                .status_code == 400, body
            assert authenticated_client.post('/api/display/theme', json={'theme': 'neon', **body}) \
                .status_code == 400, body
        assert authenticated_client.get('/api/display/state').status_code == 400
        assert authenticated_client.get('/api/display/state?tournament_id=abc').status_code == 400

    def test_unknown_tournament_is_404(self, authenticated_client):
        assert authenticated_client.post('/api/display/mode', json={'mode': 'bracket', 'tournament_id': 99999}) \
            .status_code == 404
        assert authenticated_client.post('/api/display/theme', json={'theme': 'neon', 'tournament_id': 99999}) \
            .status_code == 404
        assert authenticated_client.get('/api/display/state?tournament_id=99999').status_code == 404

    def test_theme_only_changes_that_tournament(self, app, authenticated_client):
        with app.app_context():
            a, b = _tournament('A'), _tournament('B')
        authenticated_client.post('/api/display/theme', json={'theme': 'hacker', 'tournament_id': b})
        assert authenticated_client.post('/api/display/theme', json={'theme': 'neon', 'tournament_id': a}) \
            .status_code == 200
        assert authenticated_client.get(f'/api/display/state?tournament_id={a}').get_json()['theme'] == 'neon'
        assert authenticated_client.get(f'/api/display/state?tournament_id={b}').get_json()['theme'] == 'hacker'

    def test_every_internal_caller_passes_tournament_id(self):
        """The pages that call the display endpoints all name their tournament."""
        call = re.compile(r"""(?:\bfetch|apiFetch)\(\s*['"`](/api/display/(?:mode|state|theme))(['"`?][^)]*)""")
        found = 0
        for f in list((ROOT / 'app' / 'static').rglob('*.js')) + list((ROOT / 'app' / 'templates').rglob('*.html')):
            text = f.read_text()
            for m in call.finditer(text):
                found += 1
                window = text[m.start():m.start() + 600]
                assert 'tournament_id' in window, f'{f.relative_to(ROOT)}: {m.group(0)[:80]}'
        assert found >= 10

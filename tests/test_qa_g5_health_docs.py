"""
QA fixes, group G5: the event health page (app/health.py, app/presence.py,
health.js), the audit log page, and the operator docs (README, .python-version).
"""
from datetime import timedelta
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from app import audit, db, presence, socketio
from app.brackets import (PLAYOFF_ROUND, complete_match_with_winner, generate_bracket,
                          seed_playoffs)
from app.models import DisplayState, Match, Team, Tournament, TVSession, utc_now

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
PAGE_CONFIG_RE = re.compile(r'<script id="page-config" type="application/json">(.*?)</script>', re.S)

IPHONE = ('Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 '
          '(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1')
ANDROID_PHONE = ('Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 '
                 '(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36')
FIRE_TV = ('Mozilla/5.0 (Linux; Android 9; AFTMM Build/PS7633) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Silk/126.0 like Chrome/126.0 Safari/537.36')
IPAD = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 '
        '(KHTML, like Gecko) Version/17.5 Safari/605.1.15')


def _tournament(name='Arena', teams=4, fmt='single_elimination', status='in_progress'):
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
    t.status = status
    db.session.commit()
    return t.id


def _finish(match_filter):
    """Decide every matching playable match (team 1 wins), in order."""
    while True:
        m = (Match.query.filter(match_filter, Match.is_completed.is_(False),
                                Match.team1_id.isnot(None), Match.team2_id.isnot(None))
             .order_by(Match.round_number, Match.match_number).first())
        if m is None:
            return
        m.team1_score, m.team2_score = 2, 1
        complete_match_with_winner(m, m.team1_id)
        db.session.commit()


def _ipad(app, tid):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['admin_id'] = 1
        sess['admin_username'] = 'testadmin'
    sio = socketio.test_client(app, flask_test_client=client)
    sio.emit('join_tournament', {'tournament_id': tid, 'page': 'ipad'})
    return sio


class Screen:
    """A browser on /display/live/<tid> joined like live.js, with a user agent."""

    def __init__(self, app, tid, user_agent=None):
        self.headers = {'User-Agent': user_agent} if user_agent else {}
        self.client = app.test_client()
        html = self.client.get(f'/display/live/{tid}', headers=self.headers).get_data(as_text=True)
        self.code = json.loads(PAGE_CONFIG_RE.search(html).group(1))['tvCode']
        self.sio = socketio.test_client(app, flask_test_client=self.client, headers=self.headers)
        self.sio.emit('join_tournament', {'tournament_id': tid})
        self.sio.emit('join_tv', {'code': self.code})


def _health(client):
    r = client.get('/api/health')
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def _card(data, tid):
    return next(t for t in data['tournaments'] if t['id'] == tid)


# ---------------------------------------------------------------- V2.8 stages built on demand

class TestBreaksBetweenStages:
    def test_swiss_round_done_is_not_finished(self, app, authenticated_client):
        with app.app_context():
            sw = _tournament('Swiss Open', teams=4, fmt='swiss')
            _finish(Match.tournament_id == sw)
            assert Match.query.filter_by(tournament_id=sw, is_completed=False).count() == 0
            done = _tournament('Done', teams=2)
            _finish(Match.tournament_id == done)
        _ipad(app, sw)
        data = _health(authenticated_client)
        card = _card(data, sw)
        assert card['phase'] == 'between_rounds'
        assert card['status'] == 'amber'
        step = ("Swiss Open: Swiss round 1 is complete. Press 'Next Swiss Round' on its "
                "Manage page, or 'Finish tournament' if that was the last round")
        assert card['warnings'][0] == step and step in data['warnings']
        # the TV check still runs during the break (amber, not an alarm)
        assert 'Swiss Open is running but no TV is connected' in card['warnings']
        # listed with the running tournaments, above finished ones
        ids = [t['id'] for t in data['tournaments']]
        assert ids.index(sw) < ids.index(done)

    def test_swiss_next_round_makes_it_running_again(self, app, authenticated_client):
        from app.brackets import create_next_swiss_round
        with app.app_context():
            sw = _tournament('Swiss Open', teams=4, fmt='swiss')
            _finish(Match.tournament_id == sw)
            ok, _ = create_next_swiss_round(sw)
            assert ok
        card = _card(_health(authenticated_client), sw)
        assert card['phase'] == 'running'
        assert not any('Next Swiss Round' in w for w in card['warnings'])

    def test_rr_playoffs_group_done_asks_for_seeding(self, app, authenticated_client):
        with app.app_context():
            rrp = _tournament('RRP Cup', teams=4, fmt='round_robin_playoffs')
            _finish(db.and_(Match.tournament_id == rrp, Match.round_number < PLAYOFF_ROUND))
        Screen(app, rrp)
        _ipad(app, rrp)
        card = _card(_health(authenticated_client), rrp)
        assert card['phase'] == 'between_phases' and card['status'] == 'amber'
        assert card['warnings'] == ["RRP Cup: the group stage is complete. "
                                    "Press 'Advance Top 4 to Playoffs' on its Manage page"]
        assert 'has no current match' not in ' '.join(card['warnings'])

        with app.app_context():
            ok, _ = seed_playoffs(rrp)
            assert ok
            db.session.commit()
            from app.brackets import set_next_current_match
            set_next_current_match(rrp)
            db.session.commit()
        card = _card(_health(authenticated_client), rrp)
        assert card['phase'] == 'running' and card['warnings'] == []

    def test_rr_playoffs_final_decided_is_finished(self, app, authenticated_client):
        with app.app_context():
            rrp = _tournament('RRP Cup', teams=4, fmt='round_robin_playoffs')
            _finish(db.and_(Match.tournament_id == rrp, Match.round_number < PLAYOFF_ROUND))
            seed_playoffs(rrp)
            db.session.commit()
            _finish(Match.tournament_id == rrp)
        card = _card(_health(authenticated_client), rrp)
        assert (card['phase'], card['status'], card['warnings']) == ('finished', 'done', [])

    def test_closed_registration_tournament_between_rounds_stays_listed(self, app, authenticated_client):
        """Closed registration: status stays 'ready' while the bracket is played."""
        with app.app_context():
            sw = _tournament('Closed Swiss', teams=4, fmt='swiss', status='ready')
            _finish(Match.tournament_id == sw)
            assert Match.query.filter_by(tournament_id=sw, is_current=True).count() == 0
            signup = Tournament(name='Signup only', format='swiss')
            db.session.add(signup)
            db.session.commit()
            signup_id = signup.id
        data = _health(authenticated_client)
        assert _card(data, sw)['phase'] == 'between_rounds'
        assert signup_id not in [t['id'] for t in data['tournaments']]

    def test_completed_status_is_finished_and_listed_while_recent_or_in_use(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Cup', teams=2)
            _finish(Match.tournament_id == tid)
            db.session.get(Tournament, tid).status = 'completed'
            db.session.commit()
        # finished just now: still listed (as done), also after a restart
        card = _card(_health(authenticated_client), tid)
        assert (card['phase'], card['status']) == ('finished', 'done')
        with app.app_context():
            from datetime import timedelta
            from app.models import utc_now
            for m in Match.query.filter_by(tournament_id=tid):
                m.completed_at = utc_now() - timedelta(days=2)
            db.session.commit()
        # finished days ago and nothing on it since this server started: not listed
        assert tid not in [t['id'] for t in _health(authenticated_client)['tournaments']]
        presence.note_activity(tid)
        card = _card(_health(authenticated_client), tid)
        assert (card['phase'], card['status']) == ('finished', 'done')

    def test_finished_match_still_flagged_current_is_not_running(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Cup', teams=2)
            _finish(Match.tournament_id == tid)
            m = Match.query.filter_by(tournament_id=tid).one()
            m.is_current = True  # e.g. "Force Active" on a decided match
            db.session.commit()
        card = _card(_health(authenticated_client), tid)
        assert card['phase'] == 'finished' and card['warnings'] == []


# ---------------------------------------------------------------- V3.8 stuck countdown

class TestStuckCountdown:
    def _set(self, app, tid, mode, started_ago):
        with app.app_context():
            state = DisplayState.for_tournament(tid)
            state.mode = mode
            state.timer_duration = 150
            state.timer_started_at = utc_now() - timedelta(seconds=started_ago)
            db.session.commit()

    def test_countdown_long_after_the_clock_started_warns(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Arena')
        Screen(app, tid)
        _ipad(app, tid)
        self._set(app, tid, 'countdown', 40)
        card = _card(_health(authenticated_client), tid)
        assert card['warnings'] == ['Arena: the TVs are stuck on the 3-2-1 countdown. '
                                    'Press Scoreboard on the iPad']
        assert card['status'] == 'amber'

    def test_countdown_just_started_or_scoreboard_is_fine(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Arena')
        Screen(app, tid)
        _ipad(app, tid)
        self._set(app, tid, 'countdown', -3)  # still in the 3-2-1
        assert _card(_health(authenticated_client), tid)['warnings'] == []
        self._set(app, tid, 'scoreboard', 40)
        assert _card(_health(authenticated_client), tid)['warnings'] == []


# ---------------------------------------------------------------- V6.1 database on Heroku

class TestDatabaseBackend:
    def test_local_sqlite_is_fine(self, app, authenticated_client, monkeypatch):
        monkeypatch.delenv('DYNO', raising=False)
        monkeypatch.setattr(socketio, 'async_mode', 'gevent')
        data = _health(authenticated_client)
        assert data['server']['db_backend'] == 'sqlite'
        assert data['server']['db_ephemeral'] is False
        assert data['status'] == 'green' and data['warnings'] == []

    def test_sqlite_on_heroku_is_red(self, app, authenticated_client, monkeypatch):
        monkeypatch.setenv('DYNO', 'web.1')
        monkeypatch.setenv('SECRET_KEY', 'set')
        monkeypatch.setattr(socketio, 'async_mode', 'gevent')
        data = _health(authenticated_client)
        assert data['server']['db_ephemeral'] is True
        assert data['status'] == 'red'
        assert any('temporary SQLite file on the Heroku dyno' in w and 'heroku-postgresql' in w
                   for w in data['warnings'])

    def test_missing_secret_key_on_heroku_warns(self, app, authenticated_client, monkeypatch):
        import app.health as health
        monkeypatch.setenv('DYNO', 'web.1')
        monkeypatch.delenv('SECRET_KEY', raising=False)
        monkeypatch.setattr(health, 'database_info', lambda: ('postgresql', False))
        monkeypatch.setattr(socketio, 'async_mode', 'gevent')
        data = _health(authenticated_client)
        assert data['status'] == 'amber'
        assert [w for w in data['warnings'] if w.startswith('SECRET_KEY is not set')]


# ---------------------------------------------------------------- V4.5 phones are not TVs

class TestPhonesAndIframes:
    def test_device_of(self):
        assert presence.device_of(IPHONE) == 'phone'
        assert presence.device_of(ANDROID_PHONE) == 'phone'
        assert presence.device_of(FIRE_TV) is None
        assert presence.device_of(IPAD) is None
        assert presence.device_of('') is None and presence.device_of(None) is None

    @pytest.mark.parametrize('user_agent', [
        # Android TV browsers / WebViews often claim "Mobile Safari"
        'Mozilla/5.0 (Linux; Android 11; SHIELD Android TV Build/RQ1A.210105.003; wv) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Version/4.0 Chrome/120.0.6099.230 Mobile Safari/537.36',
        'Mozilla/5.0 (Linux; Android 10; BRAVIA 4K VH2 Build/QTG3.200305.006.S292) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36',
        'Mozilla/5.0 (Linux; Android 12; Chromecast) AppleWebKit/537.36 (KHTML, like Gecko) '
        'Chrome/120.0 Mobile Safari/537.36 CrKey/1.56.500000 DeviceType/AndroidTV',
        'Mozilla/5.0 (Linux; Android 9; AFTKA Build/PS7624) AppleWebKit/537.36 (KHTML, like Gecko) '
        'Silk/120.0 like Chrome/120.0 Mobile Safari/537.36',
        'Mozilla/5.0 (SMART-TV; Linux; Tizen 6.0) AppleWebKit/537.36 (KHTML, like Gecko) '
        '76.0.3809.146/6.0 TV Safari/537.36',
        'Mozilla/5.0 (Web0S; Linux/SmartTV) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/79.0 Safari/537.36',
    ])
    def test_tv_browsers_are_never_phones(self, user_agent):
        assert presence.device_of(user_agent) is None

    def test_android_tv_on_the_tv_page_counts_as_a_tv(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Box')
        tv = Screen(app, tid, 'Mozilla/5.0 (Linux; Android 11; SHIELD Android TV Build/RQ1A; wv) '
                              'AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/120.0 Mobile Safari/537.36')
        _ipad(app, tid)
        card = _card(_health(authenticated_client), tid)
        assert [(m['tv_code'], m['device']) for m in card['monitors']] == [(tv.code, None)]
        assert card['status'] == 'green' and card['warnings'] == []

    def test_phone_on_the_tv_page_does_not_silence_the_alarm(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Spacey')
        phone = Screen(app, tid, IPHONE)
        _ipad(app, tid)
        data = _health(authenticated_client)
        card = _card(data, tid)
        assert [(m['tv_code'], m['device']) for m in card['monitors']] == [(phone.code, 'phone')]
        assert card['status'] == 'red'
        assert card['warnings'] == [f'Spacey is running but no TV is connected '
                                    f'(only a phone has its TV page open: {phone.code})']
        assert data['status'] == 'red'

        tv = Screen(app, tid, FIRE_TV)
        card = _card(_health(authenticated_client), tid)
        assert card['status'] == 'green' and card['warnings'] == []
        assert {m['tv_code']: m['device'] for m in card['monitors']} == {phone.code: 'phone', tv.code: None}

    def test_bracket_iframe_of_a_tv_is_not_a_viewer(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament()
        screen = Screen(app, tid)
        iframe = socketio.test_client(app, flask_test_client=screen.client)
        iframe.emit('join_tournament', {'tournament_id': tid})
        assert presence.counts() == {'tv': 1, 'controller': 0, 'viewer': 0}
        # a spectator on the public bracket page is a viewer
        spectator = socketio.test_client(app, flask_test_client=app.test_client())
        spectator.emit('join_tournament', {'tournament_id': tid})
        assert presence.counts() == {'tv': 1, 'controller': 0, 'viewer': 1}
        # once the TV page is gone its browser's other sockets are viewers again
        screen.sio.disconnect()
        assert presence.counts() == {'tv': 0, 'controller': 0, 'viewer': 2}
        assert _health(authenticated_client)['server']['connections']['viewer'] == 2


# ---------------------------------------------------------------- L5.2 / V3.8 fewer, clearer lines

class TestDisconnectedTvLines:
    def test_one_line_per_tournament(self, app, authenticated_client):
        with app.app_context():
            tid = _tournament('Main')
            later = Tournament(name='Later', format='single_elimination')
            db.session.add(later)
            db.session.commit()
            for i in range(7):
                db.session.add(TVSession(code=f'GONE0{i}', tournament_id=tid,
                                         last_seen=utc_now() - timedelta(minutes=2)))
            db.session.add(TVSession(code='LATER1', tournament_id=later.id, last_seen=utc_now()))
            db.session.commit()
        _ipad(app, tid)
        data = _health(authenticated_client)
        lines = [w for w in data['warnings'] if 'disconnected' in w]
        assert lines == ['Main: 7 TVs disconnected in the last 15 min (GONE00, GONE01, GONE02, '
                         'GONE03, GONE04 +2 more). Check them, or ignore this if they were '
                         'closed on purpose']
        # a TV of a tournament that is not running is no alarm
        assert not any('LATER1' in w for w in data['warnings'])

    def test_other_tvs_show_the_tournament_name(self, app, authenticated_client):
        with app.app_context():
            later = Tournament(name='Double Trouble', format='single_elimination')
            db.session.add(later)
            db.session.commit()
            tid = later.id
        screen = Screen(app, tid)
        other = _health(authenticated_client)['other_tvs']
        assert [(tv['tv_code'], tv['tournament_id'], tv['tournament_name']) for tv in other] == \
            [(screen.code, tid, 'Double Trouble')]


# ---------------------------------------------------------------- L5.3 audit log

class TestAuditPage:
    def _rows(self, app):
        with app.app_context():
            tid = _tournament('Main Event')
            m = Match.query.filter_by(tournament_id=tid).first()
            for i in range(5):
                audit.record('match.score', f'POINT-TAP {i}', tournament_id=tid, match_id=m.id)
            before = audit.match_state(m)
            after = dict(before, team2='Bolt Brigade', team2_id=999999)
            audit.record('match.edit', 'Match edited: A vs B', tournament_id=tid, match_id=m.id,
                         details={'action': 'edit', 'before': before, 'after': after,
                                  'changed': ['team2', 'team2_id']})
            db.session.commit()
            return tid, m.id, before['team2']

    def test_score_taps_hidden_by_default(self, app, authenticated_client):
        tid, mid, _ = self._rows(app)
        page = authenticated_client.get('/admin/audit').get_data(as_text=True)
        assert 'POINT-TAP' not in page and 'Match edited' in page
        assert 'id="scores-hidden-note"' in page and 'scores=show' in page
        page = authenticated_client.get('/admin/audit?scores=show').get_data(as_text=True)
        assert page.count('POINT-TAP') == 5 and 'id="scores-hidden-note"' not in page
        # one match's history, or the match.score action, always shows them
        assert authenticated_client.get(f'/admin/audit?match_id={mid}').get_data(as_text=True) \
            .count('POINT-TAP') == 5
        assert authenticated_client.get('/admin/audit?action=match.score').get_data(as_text=True) \
            .count('POINT-TAP') == 5

    def test_show_scores_survives_paging(self, app, authenticated_client):
        with app.app_context():
            for i in range(120):
                audit.record('match.score', f'tap-{i:03d}', tournament_id=3)
            db.session.commit()
        page = authenticated_client.get('/admin/audit?scores=show').get_data(as_text=True)
        older = re.search(r'href="([^"]+)"[^>]*id="audit-older"', page).group(1).replace('&amp;', '&')
        assert 'scores=show' in older
        assert 'tap-000' in authenticated_client.get(older).get_data(as_text=True)

    def test_match_edit_says_what_changed(self, app, authenticated_client):
        _, _, old_team2 = self._rows(app)
        page = authenticated_client.get('/admin/audit').get_data(as_text=True)
        assert f'team 2 {old_team2} → Bolt Brigade' in page

    def test_times_are_shown_in_local_time(self, app, authenticated_client):
        self._rows(app)
        page = authenticated_client.get('/admin/audit').get_data(as_text=True)
        assert re.search(r'<time class="local-time" datetime="[^"]+\+00:00"', page)
        assert 'toLocaleString' in page and 'Time (UTC)' not in page

    def test_describe_match_changes(self):
        before = {'team1_id': 1, 'team1': 'Servo', 'team2_id': 2, 'team2': 'Circuit Breakers',
                  'team1_score': 1, 'team2_score': 0, 'winner_id': None,
                  'is_completed': False, 'is_current': True}
        after = dict(before, team2_id=3, team2='Bolt Brigade', team1_score=3, winner_id=1,
                     is_completed=True)
        assert audit.describe_match_changes(before, after) == (
            'team 2 Circuit Breakers → Bolt Brigade; score 1–0 → 3–0; winner none → Servo; '
            'marked finished')
        assert audit.describe_match_changes(before, before) == ''
        assert audit.describe_match_changes([1, 0], [2, 0]) == ''
        assert audit.describe_match_changes(None, after) == ''


# ---------------------------------------------------------------- health.js

def _run_health_js(tmp_path, response):
    scenario = tmp_path / 'scenario.json'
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
    def test_renders_phases_phones_names_and_database(self, tmp_path):
        data = {
            'status': 'red', 'warnings': ['x'],
            'server': {'realtime_ok': True, 'async_mode': 'gevent', 'db_ok': True,
                       'db_latency_ms': 1.5, 'db_backend': 'sqlite', 'db_ephemeral': True,
                       'connections': {'tv': 1, 'controller': 1, 'viewer': 0}},
            'tournaments': [{
                'id': 4, 'name': 'Swiss Open', 'status': 'amber', 'phase': 'between_rounds',
                'current_match': None, 'display': {'mode': 'countdown', 'theme': 'neon'},
                'clock': None, 'controllers': 1, 'last_activity_age_s': 5,
                'monitors': [{'tv_code': 'PHONE1', 'device': 'phone',
                              'connected_since': '2026-12-03T10:00:00+00:00'}],
                'warnings': ['w'], 'notes': []}],
            'unassigned_tvs': [],
            'other_tvs': [{'tv_code': 'VG869C', 'tournament_id': 9, 'tournament_name': 'Double Trouble',
                           'connected_since': '2026-12-03T10:00:00+00:00'}],
            'recent_audit': [{'created_at': '2026-12-03T20:41:14+00:00', 'age_s': 3, 'actor': 'a',
                              'action': 'x', 'summary': 's'}],
        }
        out = _run_health_js(tmp_path, data)
        texts = [e['text'] for e in out['created']]
        assert 'Next round?' in texts
        assert any(t.startswith('PHONE1 (phone, not a TV?)') for t in texts)
        assert any('VG869C' in t and 'showing Double Trouble' in t for t in texts)
        assert not any('#9' in t for t in texts)
        assert out['elements']['srv-db']['text'] == 'TEMPORARY (sqlite, lost on restart)'
        assert 'status-red' in out['elements']['srv-db']['classes']
        assert any(t.startswith('3-2-1 countdown') for t in texts)

    def test_database_ok_shows_the_backend(self, tmp_path):
        data = {'status': 'green', 'warnings': [],
                'server': {'realtime_ok': True, 'db_ok': True, 'db_latency_ms': 2.5,
                           'db_backend': 'postgresql', 'db_ephemeral': False},
                'tournaments': [], 'unassigned_tvs': [], 'other_tvs': [], 'recent_audit': []}
        out = _run_health_js(tmp_path, data)
        assert out['elements']['srv-db']['text'] == 'OK (postgresql, 2.5 ms)'
        assert 'status-green' in out['elements']['srv-db']['classes']

    def test_finished_card_shows_no_missing_tv_in_red(self, tmp_path):
        def card(status, phase):
            return {'id': 1, 'name': 'Cup', 'status': status, 'phase': phase, 'current_match': None,
                    'display': {'mode': 'waiting'}, 'clock': None, 'controllers': 0,
                    'last_activity_age_s': None, 'monitors': [], 'warnings': [], 'notes': []}

        def value_classes(status, phase):
            data = {'status': 'green', 'warnings': [], 'server': {'db_ok': True},
                    'tournaments': [card(status, phase)], 'unassigned_tvs': [], 'other_tvs': [],
                    'recent_audit': []}
            created = _run_health_js(tmp_path, data)['created']
            return {e['text']: e['className'] for e in created
                    if 'hc-value' in e['className'] and e['text'] in ('none connected', '0')}

        assert value_classes('done', 'finished') == {'none connected': 'hc-value', '0': 'hc-value'}
        assert value_classes('idle', 'not_started') == {'none connected': 'hc-value', '0': 'hc-value'}
        assert value_classes('red', 'running') == {'none connected': 'hc-value text-bad',
                                                   '0': 'hc-value text-warn'}


# ---------------------------------------------------------------- docs and runtime

class TestDocs:
    readme = (ROOT / 'README.md').read_text()

    def test_python_version_file_replaces_runtime_txt(self):
        assert not (ROOT / 'runtime.txt').exists()
        assert (ROOT / '.python-version').read_text().strip() == '3.11'

    def test_quick_start_sets_the_admin_password(self):
        quick_start = self.readme.split('## Quick Start', 1)[1].split('## Project Structure', 1)[0]
        assert "ADMIN_PASSWORD='choose-a-password' flask --app run run --port 5001" in quick_start
        assert 'random password' in quick_start
        assert 'flask --app run set-admin-password admin' in quick_start

    def test_heroku_checklist(self):
        deploy = self.readme.split('### Heroku', 1)[1].split('### Environment Variables', 1)[0]
        steps = ['heroku addons:create heroku-postgresql', 'ADMIN_PASSWORD=',
                 'heroku pg:backups:capture', 'git push heroku', 'heroku releases:output',
                 'heroku run "flask --app run db current"', 'heroku ps:restart']
        positions = [deploy.index(s) for s in steps]
        assert positions == sorted(positions), 'checklist steps out of order'
        assert 'ALLOW_EPHEMERAL_SQLITE' in deploy and 'non-fast-forward' in deploy

    def test_running_the_event_and_troubleshooting(self):
        running = self.readme.split('### Running the event', 1)[1].split('## External API', 1)[0]
        for text in ('**TV Display**', '/display/live/<tournament id>', '**iPad Input**',
                     '/input/tournament/<tournament id>/ipad', '### If something goes wrong',
                     'Refresh TV', 'were **not** saved', 'Next Swiss Round',
                     'Advance Top 4 to Playoffs'):
            assert text in running, text

    def test_no_controls_that_do_not_exist(self):
        assert 'Enable `Open Registration` mode' not in self.readme
        assert 'flask run\n' not in self.readme
        assert 'localhost:5000' not in self.readme
        assert 'localhost:5000' not in (ROOT / 'docs' / 'API.md').read_text()

"""
G3 – iPad controller fixes from the event QA run.

The page script (app/static/js/ipad.js) runs in Node through
tests/js/ipad_harness.js: a fake browser whose Socket.IO connection answers
(or does not answer) each emit, can drop and come back, and whose clock can
be moved. The page templates and app/blueprints/input.py are checked through
the Flask test client.
"""
import json
import pathlib
import re
import shutil
import subprocess
from datetime import timedelta

import pytest

from app import db, presence, socketio
from app.brackets import generate_bracket
from app.models import Match, Team, Tournament, TVSession, utc_now

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'ipad_harness.js'
IPAD_JS = ROOT / 'app' / 'static' / 'js' / 'ipad.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
PAGE_CONFIG_RE = re.compile(r'<script id="page-config" type="application/json">(.*?)</script>', re.S)
NOW = 1_800_000_000_000  # ms


# ---------------------------------------------------------------- helpers

def make(name='Cup', fmt='single_elimination', n=4, players=('a', 'b'), timer=150):
    t = Tournament(name=name, format=fmt, status='in_progress', timer_duration=timer)
    db.session.add(t)
    db.session.commit()
    teams = [Team(name=f'{name} T{i}', player1=players[0], player2=players[1], tournament_id=t.id)
             for i in range(n)]
    db.session.add_all(teams)
    db.session.commit()
    generate_bracket(t.id, fmt, [x.id for x in teams])
    return t.id


def page(client, url):
    resp = client.get(url)
    assert resp.status_code == 200, url
    return resp.get_data(as_text=True)


def page_config(client, tid):
    html = page(client, f'/input/tournament/{tid}/ipad')
    return json.loads(PAGE_CONFIG_RE.search(html).group(1)), html


def iso(ms):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def state(mode='scoreboard', started_ms=None, duration=None, current=None, **extra):
    data = {'mode': mode, 'theme': 'dark-orange', 'tournament_id': extra.pop('tournament_id', 1),
            'timer_started_at': iso(started_ms) if started_ms else None,
            'timer_duration': duration, 'server_time': iso(NOW)}
    if current is not None:
        data['current_match'] = current
    data.update(extra)
    return data


def run(tmp_path, config, steps, responses=None, script=IPAD_JS, **scenario):
    f = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    base = {'/api/display/state': state(tournament_id=config.get('tournamentId', 1)),
            '/api/tv/sessions': [], '/api/tournament/': {}, '/display/outcome/': {'__status': 404}}
    base.update(responses or {})
    f.write_text(json.dumps({'pageConfig': config, 'responses': base, 'steps': steps, 'now': NOW, **scenario}))
    result = subprocess.run([NODE, str(HARNESS), str(script), str(f)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def el(out, element_id):
    return out['elements'].get(element_id, {'text': '', 'classes': [], 'display': None, 'disabled': False})


def emitted(out, name):
    return [payload for n, payload in out['emits'] if n == name]


def posts(out, prefix=''):
    return [f for f in out['fetches'] if f['method'] == 'POST' and f['url'].startswith(prefix)]


def cfg(**over):
    """A page config like the server renders for a live 3-1 style match."""
    base = {'tournamentId': 1, 'serverTVCode': '', 'serverTVUnassigned': False, 'currentMatchId': 10,
            'team1Id': 101, 'team2Id': 102, 'team1Name': 'Delta Force', 'team2Name': 'Zeta',
            'team1Score': 0, 'team2Score': 0, 'hasTeam1': True, 'hasTeam2': True,
            'timerDuration': 60, 'format': 'single_elimination', 'loginUrl': '/login?next=/input/tournament/1/ipad'}
    base.update(over)
    return base


# ---------------------------------------------------------------- server-rendered page

class TestIpadPage:
    def test_no_current_match_hides_live_controls(self, app, authenticated_client):
        with app.app_context():
            tid = make()
            Match.query.filter_by(tournament_id=tid).update({'is_current': False})
            db.session.commit()
        config, html = page_config(authenticated_client, tid)
        assert config['currentMatchId'] is None
        assert re.search(r'class="score-section d-none"', html)
        assert re.search(r'id="start-match-btn"[^>]*\s+disabled', html)
        assert re.search(r'id="win-btn-1-wrap"[^>]*\s+disabled', html)
        assert 'id="tournament-banner"' in html and 'class="tournament-banner d-none"' not in html

    def test_live_match_shows_controls_clock_and_real_timer(self, app, authenticated_client):
        with app.app_context():
            tid = make(timer=20)
        config, html = page_config(authenticated_client, tid)
        assert config['currentMatchId'] and config['timerDuration'] == 20
        assert config['loginUrl'].startswith('/login?next=')
        assert 'class="score-section "' in html or 'class="score-section"' in html
        assert 'id="ipad-clock"' in html and '0:20' in html
        assert 'Default: 2:30' not in html
        assert 'Match length: 0:20' in html
        assert 'class="tournament-banner d-none"' in html
        for elem in ('conn-banner', 'ipad-toast', 'confirm-error', 'confirm-score-warning', 'confirm-level',
                     'confirm-team1-name', 'confirm-reload-btn', 'mode-winner'):
            assert f'id="{elem}"' in html, elem

    def test_no_lone_ampersand_without_player_names(self, app, authenticated_client):
        with app.app_context():
            tid = make(players=('', ''))
            mid = Match.query.filter_by(tournament_id=tid, is_current=True).first().id
        _, html = page_config(authenticated_client, tid)
        players = re.findall(r'id="team[12]-players">(.*?)</div>', html, re.S)
        assert players and all(p.strip() == '' for p in players)
        for url in (f'/input/match/{mid}', f'/input/tournament/{tid}/remote'):
            body = page(authenticated_client, url)
            assert not re.search(r'<small>\s*&amp;\s*</small>|<small>\s*&\s*</small>', body), url
        with app.app_context():
            t = Team.query.filter_by(tournament_id=tid).first()
            t.player1 = 'Ann'
            db.session.commit()
        body = page(authenticated_client, f'/input/tournament/{tid}/remote')
        assert '<small>Ann</small>' in body

    def test_completed_matches_cannot_be_picked(self, app, authenticated_client):
        with app.app_context():
            tid = make()
            m = Match.query.filter_by(tournament_id=tid, is_current=True).first()
            m.is_completed, m.is_current, m.winner_id = True, False, m.team1_id
            db.session.commit()
            done_id = m.id
        _, html = page_config(authenticated_client, tid)
        option = re.search(r'<div class="match-option[^"]*"[^>]*data-match-id="%d"' % done_id, html, re.S).group(0)
        assert 'not-playable' in option and 'selectMatch' not in option


class TestSessionTV:
    def _tv(self, app, code, tournament_id=None, online=False):
        with app.app_context():
            tv = TVSession(code=code, tournament_id=tournament_id, last_seen=utc_now())
            db.session.add(tv)
            db.session.commit()
        if online:
            client = app.test_client()
            sio = socketio.test_client(app, flask_test_client=client)
            sio.emit('join_tv', {'code': code})
            return sio
        return None

    def _pair(self, client, code):
        with client.session_transaction() as sess:
            sess['tv_code'] = code

    def test_other_tournaments_tv_is_not_listed(self, app, authenticated_client):
        with app.app_context():
            a, b = make('A'), make('B')
        self._tv(app, 'AAAAAA', tournament_id=a, online=True)
        self._pair(authenticated_client, 'AAAAAA')
        config, _ = page_config(authenticated_client, b)
        assert config['serverTVCode'] == '' and config['serverTVUnassigned'] is False
        config, _ = page_config(authenticated_client, a)
        assert config['serverTVCode'] == 'AAAAAA' and config['serverTVUnassigned'] is False

    def test_unassigned_online_tv_is_offered_for_assignment(self, app, authenticated_client):
        presence.reset()
        with app.app_context():
            a = make('A')
        sio = self._tv(app, 'QQ8KJR', online=True)
        self._pair(authenticated_client, 'QQ8KJR')
        config, _ = page_config(authenticated_client, a)
        assert config['serverTVCode'] == 'QQ8KJR' and config['serverTVUnassigned'] is True
        sio.disconnect()
        config, _ = page_config(authenticated_client, a)
        # A screen that is off is listed but never assigned automatically
        assert config['serverTVUnassigned'] is False


class TestInputIndex:
    def test_tv_list_shows_online_first_and_hides_long_gone_codes(self, app, authenticated_client):
        presence.reset()
        with app.app_context():
            tid = make('Arena 1')
            db.session.add_all([
                TVSession(code='OLD111', last_seen=utc_now() - timedelta(hours=3)),
                TVSession(code='RECENT', last_seen=utc_now() - timedelta(minutes=5)),
                TVSession(code='LIVE22', last_seen=utc_now(), tournament_id=tid),
            ])
            db.session.commit()
        sio = socketio.test_client(app, flask_test_client=app.test_client())
        sio.emit('join_tv', {'code': 'LIVE22'})
        html = page(authenticated_client, '/input/')
        assert 'OLD111' not in html
        assert '1 old TV code not seen for 15+ minutes hidden' in html
        assert html.index('LIVE22') < html.index('RECENT')
        live_row = html[html.index('id="tv-row-LIVE22"'):html.index('id="tv-row-RECENT"')]
        assert 'Online' in live_row and 'Shows Arena 1' in live_row
        recent_row = html[html.index('id="tv-row-RECENT"'):]
        assert 'Offline · seen 5 min ago' in recent_row and 'Shows no tournament yet' in recent_row
        assert 'All Screens' not in html
        assert '>Active<' not in html and 'In progress' in html

    def test_paired_tv_without_tournament_gets_a_choice(self, app, authenticated_client):
        with app.app_context():
            make('Arena 1')
            db.session.add(TVSession(code='Q8WQRH', last_seen=utc_now()))
            db.session.commit()
        with authenticated_client.session_transaction() as sess:
            sess['tv_code'] = 'Q8WQRH'
        html = page(authenticated_client, '/input/')
        assert 'id="pair-banner"' in html and 'It shows no tournament yet' in html
        assert "assignTVTo('Q8WQRH'" in html
        # The QR code URL is /pair/<code> (no /auth prefix)
        assert r'/\/pair\/([A-Za-z0-9]{6})/i' in html

    def test_status_badges(self, app, authenticated_client):
        with app.app_context():
            for status in ('registration', 'completed'):
                db.session.add(Tournament(name=f'T-{status}', status=status))
            db.session.commit()
        html = page(authenticated_client, '/input/')
        assert 'Registration open' in html and 'Finished' in html


class TestMatchList:
    def test_finished_tournament_lists_its_matches(self, app, authenticated_client):
        with app.app_context():
            tid = make('Mini', n=2)
            m = Match.query.filter_by(tournament_id=tid).one()
            m.team1_score, m.team2_score, m.winner_id = 3, 1, m.team1_id
            m.is_completed, m.is_current = True, False
            db.session.commit()
        html = page(authenticated_client, f'/input/tournament/{tid}')
        assert 'Finished matches (1)' in html and 'Mini T0' in html
        assert 'All matches are finished' in html


# ---------------------------------------------------------------- score taps (contract C1)

@needs_node
class TestScoreTaps:
    def test_taps_are_sent_as_deltas_and_the_server_answer_wins(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=4), [
            ['call', 'updateScore', [1, 1]],
            ['call', 'updateScore', [1, 1]],
            ['call', 'updateScore', [2, -1]],
            ['eval', "document.getElementById('team1-score').textContent"],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 5, 'team2_score': 7}],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 6, 'team2_score': 7}],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 6, 'team2_score': 6}],
        ])
        # C10: taps name the team (contract C9 adds a tap_id, see test_qa2_h3.py)
        sent = emitted(out, 'update_score')
        assert [{k: v for k, v in p.items() if k != 'tap_id'} for p in sent] == [
            {'match_id': 10, 'team_id': 101, 'delta': 1}, {'match_id': 10, 'team_id': 101, 'delta': 1},
            {'match_id': 10, 'team_id': 102, 'delta': -1}]
        assert out['evals'] == [6]  # shown at once, before the server answered
        # Another device had added points to team 2: the server's totals are shown
        assert el(out, 'team1-score')['text'] == '6' and el(out, 'team2-score')['text'] == '6'
        assert 'score-pending' not in el(out, 'team1-score')['classes']
        assert not posts(out)

    def test_broadcast_during_a_tap_does_not_rewind_it(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [
            ['call', 'updateScore', [1, 1]],
            # Echo of an older change arrives while our tap is in flight
            ['event', 'score_update', {'match_id': 10, 'tournament_id': 1, 'team1_score': 1, 'team2_score': 3}],
            ['eval', "document.getElementById('team1-score').textContent"],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 2, 'team2_score': 3}],
        ], responses={'/api/display/state': state(current={'id': 10, 'team1_score': 2, 'team2_score': 3})})
        assert out['evals'] == [2]
        assert el(out, 'team1-score')['text'] == '2' and el(out, 'team2-score')['text'] == '3'
        # It re-read the score once the tap was answered
        assert [f['url'] for f in out['fetches']].count('/api/display/state?tournament_id=1') >= 2

    def test_broadcast_from_another_device_is_shown(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'score_update', {'match_id': 10, 'tournament_id': 1, 'team1_score': 2, 'team2_score': 5}],
            ['event', 'score_update', {'match_id': 99, 'tournament_id': 1, 'team1_score': 9, 'team2_score': 9}],
        ])
        assert el(out, 'team1-score')['text'] == '2' and el(out, 'team2-score')['text'] == '5'

    def test_logged_out_tap_shows_the_banner_and_is_reverted(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3), [
            ['call', 'updateScore', [1, 1]],
            ['ack', 'update_score', {'ok': False, 'code': 'auth',
                                     'error': 'You are logged out. Reload the page and log in again.'}],
            ['call', 'updateScore', [1, 1]],
            ['call', 'onBannerTap', []],
        ], responses={'/api/display/state': state(current={'id': 10, 'team1_score': 3, 'team2_score': 0})})
        banner = el(out, 'conn-banner')
        assert 'd-none' not in banner['classes'] and 'conn-auth' in banner['classes']
        assert el(out, 'conn-banner-text')['text'].startswith('Logged out – tap here to log in again')
        assert el(out, 'team1-score')['text'] == '3'
        # The second tap is not sent: it could not be saved
        assert len(emitted(out, 'update_score')) == 1
        assert out['location'] == '/login?next=/input/tournament/1/ipad'

    def test_auth_required_event_shows_the_banner(self, tmp_path):
        out = run(tmp_path, cfg(), [['event', 'auth_required', {'error': 'You are logged out.'}]])
        assert 'conn-auth' in el(out, 'conn-banner')['classes']

    def test_finished_match_refusal_explains_and_reloads(self, tmp_path):
        msg = 'This match is already finished. Use Undo last result to reopen it.'
        out = run(tmp_path, cfg(team1Score=3), [
            ['call', 'updateScore', [2, 1]],
            ['ack', 'update_score', {'ok': False, 'code': 'completed', 'error': msg}],
            ['timers'],
        ])
        assert msg in el(out, 'ipad-toast-text')['text']
        assert el(out, 'team2-score')['text'] == '0'
        assert out['reloaded']

    def test_unconfirmed_tap_warns_and_resyncs(self, tmp_path):
        # C9 (round 2): an unanswered tap is kept, sent again with the same
        # tap_id, and the server's answer settles it
        out = run(tmp_path, cfg(), [
            ['call', 'updateScore', [1, 1]],
            ['ackTimeout', 'update_score'],
            ['eval', "document.getElementById('team1-score').textContent"],
            ['eval', "document.getElementById('tap-status').textContent"],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 1, 'team2_score': 0}],
        ], responses={'/api/display/state': state(current={'id': 10, 'team1_score': 1, 'team2_score': 0})})
        assert out['evals'][0] == 1  # not rolled back while unanswered
        assert 'Do NOT tap again' in out['evals'][1]
        assert el(out, 'team1-score')['text'] == '1'  # what the server really has
        assert 'taps are saved' in el(out, 'ipad-toast-text')['text']

    def test_old_server_without_ack_is_not_success(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'updateScore', [1, 1]],
            ['ack', 'update_score', None],
        ], responses={'/api/display/state': state(current={'id': 10, 'team1_score': 0, 'team2_score': 0})})
        assert 'NOT saved' in el(out, 'ipad-toast-text')['text']
        assert el(out, 'team1-score')['text'] == '0'


# ---------------------------------------------------------------- connection (V3.4, V1.6a)

@needs_node
class TestConnection:
    def test_offline_banner_blocks_taps_and_reconnect_resyncs(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [
            ['disconnect'],
            ['eval', "document.getElementById('conn-banner-text').textContent"],
            ['call', 'updateScore', [1, 1]],
            ['eval', "document.getElementById('conn-banner').classList.contains('d-none')"],
            ['connect'],
        ], responses={'/api/display/state': state(mode='bracket',
                                                  current={'id': 10, 'team1_score': 1, 'team2_score': 5})})
        assert out['evals'][0].startswith('Connection lost – reconnecting')
        assert out['evals'][1] is False
        assert not emitted(out, 'update_score')
        assert 'Offline' in el(out, 'ipad-toast-text')['text'] or 'Connection back' in el(out, 'ipad-toast-text')['text']
        # Back online: banner gone, the other devices' points and the TV mode are shown
        assert 'd-none' in el(out, 'conn-banner')['classes']
        assert el(out, 'team2-score')['text'] == '5'
        assert el(out, 'current-mode-badge')['text'] == 'Bracket'
        assert len(emitted(out, 'join_tournament')) == 2

    def test_reconnect_to_a_changed_match_reloads(self, tmp_path):
        out = run(tmp_path, cfg(), [['disconnect'], ['connect'], ['timers']],
                  responses={'/api/display/state': state(current={'id': 11, 'team1_score': 0, 'team2_score': 0})})
        assert out['reloaded']

    def test_mode_badge_follows_other_devices(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'display_update', state(mode='bracket')],
            ['event', 'display_update', state(mode='message', tournament_id=2)],
        ])
        assert el(out, 'current-mode-badge')['text'] == 'Bracket'

    def test_failed_mode_change_keeps_the_badge(self, tmp_path):
        out = run(tmp_path, cfg(), [['call', 'setMode', ['bracket']]],
                  responses={'/api/display/mode': {'__status': 500, 'error': 'database is locked'}})
        assert el(out, 'current-mode-badge')['text'] == 'Live Score'
        assert el(out, 'ipad-toast-text')['text'] == 'TV change NOT saved: database is locked'
        out = run(tmp_path, cfg(), [['call', 'setMode', ['bracket']]],
                  responses={'/api/display/mode': {'__status': 401, 'error': 'Authentication required'}})
        assert 'conn-auth' in el(out, 'conn-banner')['classes']
        out = run(tmp_path, cfg(), [['call', 'setMode', ['bracket']]],
                  responses={'/api/display/mode': {'__network': True}})
        assert 'no connection' in el(out, 'ipad-toast-text')['text']

    def test_timer_set_failure_is_reported(self, tmp_path):
        out = run(tmp_path, cfg(), [['set', 'timer-minutes', '0'], ['set', 'timer-seconds', '45'],
                                    ['call', 'updateTimer', []]],
                  responses={'/api/tournament/1/timer': {'success': True, 'timer_duration': 45}})
        assert el(out, 'timer-default-label')['text'] == 'Match length: 0:45'
        assert not out['alerts']
        out = run(tmp_path, cfg(), [['call', 'updateTimer', []]],
                  responses={'/api/tournament/1/timer': {'__status': 400, 'error': 'timer_duration out of range'}})
        assert 'NOT saved' in el(out, 'ipad-toast-text')['text']


# ---------------------------------------------------------------- winner confirmation

@needs_node
class TestConfirmWinner:
    def test_success_closes_and_loads_next_match(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
            ['call', 'declareWinner', [1]],
            ['call', 'confirmWinner', []],
            ['timers'],
        ], responses={'/api/match/10/complete': {'id': 10, 'is_completed': True}})
        assert posts(out, '/api/match/10/complete')[0]['body'] == {'winner_id': 101, 'require_current': True}
        assert 'active' not in el(out, 'confirm-overlay')['classes']
        assert out['reloaded']

    @pytest.mark.parametrize('response, expect', [
        ({'__status': 401, 'error': 'Authentication required'}, 'Winner NOT saved: you are logged out'),
        ({'__network': True}, 'Winner NOT saved: no connection to the server'),
        ({'__status': 500, 'error': 'boom'}, 'Winner NOT saved: boom'),
    ])
    def test_failure_keeps_the_dialog_open_and_says_why(self, tmp_path, response, expect):
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
            ['call', 'declareWinner', [1]],
            ['call', 'confirmWinner', []],
            ['timers'],
        ], responses={'/api/match/10/complete': response})
        assert 'active' in el(out, 'confirm-overlay')['classes']
        assert el(out, 'confirm-error')['text'].startswith(expect)
        assert el(out, 'confirm-error')['display'] == 'block'
        assert not out['reloaded']
        assert not el(out, 'confirm-winner-btn')['disabled']

    def test_already_decided_elsewhere_names_the_recorded_result(self, tmp_path):
        last = {'match': {'id': 10, 'winner': {'name': 'Delta Force'}, 'loser': {'name': 'Zeta'},
                          'winner_score': 3, 'loser_score': 1}, 'can_undo': True}
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
            ['call', 'declareWinner', [2]],
            ['call', 'confirmWinner', []],
            ['timers'],
        ], responses={'/api/match/10/complete': {'__status': 400, 'error': 'Match is already completed'},
                      '/api/tournament/1/last-result': last})
        assert 'active' in el(out, 'confirm-overlay')['classes']
        assert el(out, 'confirm-error')['text'] == (
            'Winner NOT saved: this match was already decided on another device: Delta Force beat Zeta 3–1. '
            'Use Undo Last Result if that is wrong.')
        assert 'd-none' not in el(out, 'confirm-reload-btn')['classes']
        assert 'd-none' in el(out, 'confirm-winner-btn')['classes']
        # The choice made on this iPad (Zeta) was not saved: it is no longer shown
        assert el(out, 'confirm-winner-name')['text'] == ''
        assert el(out, 'confirm-score-warning')['display'] == 'none'
        assert not out['reloaded']

    def test_result_from_another_device_while_dialog_open(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
            ['call', 'declareWinner', [2]],
            ['event', 'match_complete', {'match_id': 10, 'tournament_id': 1, 'winner': {'name': 'Delta Force'},
                                         'team1_score': 3, 'team2_score': 1}],
            ['event', 'current_match_changed', {'match_id': 11, 'tournament_id': 1}],
            ['timers'],
        ])
        assert 'active' in el(out, 'confirm-overlay')['classes']
        assert el(out, 'confirm-error')['text'].startswith('Result recorded by another device: Delta Force beat Zeta 3–1.')
        assert not out['reloaded']
        out = run(tmp_path, cfg(), [
            ['event', 'match_complete', {'match_id': 10, 'tournament_id': 1, 'winner': {'name': 'Zeta'},
                                         'team1_score': 0, 'team2_score': 2}],
            ['timers'],
        ])
        assert 'Zeta beat Delta Force 2–0' in el(out, 'ipad-toast-text')['text'] and out['reloaded']

    def test_own_result_broadcast_before_the_answer_is_not_called_another_device(self, tmp_path):
        """The server broadcasts match_complete before the HTTP answer of the
        same request arrives: the confirming iPad must not flash 'Already
        decided / recorded by another device' for its own result."""
        mc = json.dumps({'match_id': 10, 'tournament_id': 1, 'winner': {'name': 'Delta Force'},
                         'team1_score': 3, 'team2_score': 1})
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
            ['call', 'declareWinner', [1]],
            ['eval', f"(confirmWinner(), socket._fire('match_complete', {mc}), "
                     "document.getElementById('confirm-title').textContent)"],
            ['timers'],
        ], responses={'/api/match/10/complete': {'id': 10, 'is_completed': True}})
        assert out['evals'] == ['Confirm Winner?']
        assert el(out, 'confirm-error')['text'] == ''
        assert 'Result saved' in el(out, 'ipad-toast-text')['text']
        assert out['reloaded']

    def test_current_match_switched_while_dialog_open_explains_instead_of_reloading(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
            ['call', 'declareWinner', [1]],
            ['event', 'current_match_changed', {'match_id': 11, 'tournament_id': 1}],
            ['timers'],
        ])
        assert not out['reloaded']
        assert 'active' in el(out, 'confirm-overlay')['classes']
        assert el(out, 'confirm-title')['text'] == 'Match changed'
        assert el(out, 'confirm-error')['text'].startswith('The current match was changed on another device.')
        assert 'd-none' in el(out, 'confirm-winner-btn')['classes']
        assert 'd-none' not in el(out, 'confirm-reload-btn')['classes']

    def test_teams_of_the_current_match_changed_reloads(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'current_match_changed', {'match_id': 10, 'tournament_id': 1, 'team1_id': 101, 'team2_id': 102}],
            ['timers'],
        ])
        assert not out['reloaded']  # same match, same teams: nothing to do
        out = run(tmp_path, cfg(), [
            ['event', 'current_match_changed', {'match_id': 10, 'tournament_id': 1, 'team1_id': 101, 'team2_id': 105}],
            ['timers'],
        ])
        assert out['reloaded']

    def test_switched_sides_elsewhere_reloads_even_with_a_tap_in_flight(self, tmp_path):
        # Round 2 (R3.1): the reload waits for the tap's answer, so the tap
        # (which names its team) is never dropped by the reload
        out = run(tmp_path, cfg(team1Score=2, team2Score=5), [
            ['call', 'updateScore', [1, 1]],
            ['event', 'score_update', {'match_id': 10, 'tournament_id': 1, 'team1_score': 5, 'team2_score': 2,
                                       'swap': True}],
            ['timers'],
            ['eval', 'location.reloaded === true'],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 5, 'team2_score': 3}],
            ['timers'],
            ['timers'],
        ])
        assert out['evals'] == [False]
        assert out['reloaded']

    def test_lower_scoring_winner_is_flagged_and_scores_are_labelled(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [['call', 'declareWinner', [2]]])
        assert el(out, 'confirm-team1-name')['text'] == 'Delta Force'
        assert el(out, 'confirm-team2-name')['text'] == 'Zeta'
        assert (el(out, 'confirm-team1-score')['text'], el(out, 'confirm-team2-score')['text']) == ('3', '1')
        warning = el(out, 'confirm-score-warning')
        assert warning['display'] == 'block'
        assert warning['text'].startswith('Zeta has FEWER points (1 vs 3)')
        assert el(out, 'confirm-winner-label')['text'] == 'Confirm anyway'
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [['call', 'declareWinner', [1]]])
        assert el(out, 'confirm-score-warning')['display'] == 'none'
        assert el(out, 'confirm-winner-label')['text'] == 'Confirm Winner'

    def test_level_time_up_preselects_nobody(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=2, team2Score=2), [
            ['event', 'winner_pending', {'match_id': 10, 'tournament_id': 1, 'team1_score': 2, 'team2_score': 2,
                                         'winner_id': None, 'winner_name': None, 'is_overtime': True}],
            ['call', 'confirmWinner', []],
        ])
        assert 'active' in el(out, 'confirm-overlay')['classes']
        assert el(out, 'confirm-level-text')['text'] == \
            'Scores are level – overtime: next point wins, or pick the winner'
        assert el(out, 'confirm-level')['display'] == 'block'
        assert 'd-none' in el(out, 'confirm-winner-btn')['classes']
        assert el(out, 'overtime-badge')['display'] == 'inline-block'
        assert not posts(out, '/api/match/')
        out = run(tmp_path, cfg(team1Score=2, team2Score=2), [
            ['event', 'winner_pending', {'match_id': 10, 'tournament_id': 1, 'team1_score': 2, 'team2_score': 2,
                                         'winner_id': None, 'is_overtime': True}],
            ['call', 'pickWinner', [2]],
            ['call', 'confirmWinner', []],
        ], responses={'/api/match/10/complete': {'id': 10}})
        assert posts(out, '/api/match/10/complete')[0]['body'] == {'winner_id': 102, 'require_current': True}

    def test_prompt_naming_the_trailing_team_is_not_preselected(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'winner_pending', {'match_id': 10, 'tournament_id': 1, 'team1_score': 161,
                                         'team2_score': 163, 'winner_id': 101, 'winner_name': 'Delta Force'}],
        ])
        assert el(out, 'confirm-level')['display'] == 'block'
        assert el(out, 'confirm-winner-name')['text'] == ''

    def test_decided_overtime_prompt(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'winner_pending', {'match_id': 10, 'tournament_id': 1, 'team1_score': 3, 'team2_score': 2,
                                         'winner_id': 101, 'winner_name': 'Delta Force', 'is_overtime': True}],
        ])
        assert el(out, 'confirm-winner-name')['text'] == 'Delta Force'
        assert el(out, 'overtime-badge')['display'] == 'inline-block'
        assert el(out, 'confirm-score-warning')['display'] == 'none'

    def test_prompt_for_another_match_is_ignored(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'winner_pending', {'match_id': 77, 'tournament_id': 1, 'team1_score': 0, 'team2_score': 0,
                                         'winner_id': 5, 'winner_name': 'X', 'is_overtime': True}],
        ])
        assert 'active' not in el(out, 'confirm-overlay')['classes']

    def test_cancel_does_not_change_the_tvs_when_already_on_scoreboard(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [['call', 'declareWinner', [1]], ['call', 'cancelConfirmation', []]])
        assert not posts(out, '/api/display/mode')


# ---------------------------------------------------------------- clock and Start (V1.6, V7.6)

@needs_node
class TestClock:
    def test_running_clock_is_shown_and_restart_asks(self, tmp_path):
        running = state(started_ms=NOW - 10_000, duration=60)
        out = run(tmp_path, cfg(), [['call', 'startCountdown', []]],
                  responses={'/api/display/state': running}, confirmAnswer=False)
        assert el(out, 'ipad-clock')['text'] == '0:50'
        assert out['confirms'] == ['The match clock is running (0:50 left). Restart the 3-2-1 and reset the clock?']
        assert not posts(out, '/api/display/mode') and not emitted(out, 'start_countdown')
        out = run(tmp_path, cfg(), [['call', 'startCountdown', []]], responses={'/api/display/state': running})
        # One request: the server sets the countdown mode together with the clock
        assert not posts(out, '/api/display/mode')
        assert emitted(out, 'start_countdown') == [{'tournament_id': 1, 'timer_duration': 60}]

    def test_first_start_does_not_ask(self, tmp_path):
        out = run(tmp_path, cfg(), [['call', 'startCountdown', []],
                                    ['ack', 'start_countdown', {'ok': True}]])
        assert out['confirms'] == []
        assert el(out, 'ipad-clock')['text'] == '1:00'
        assert el(out, 'ipad-clock-label')['text'] == 'Clock not started'

    def test_refused_start_is_reported(self, tmp_path):
        out = run(tmp_path, cfg(), [['call', 'startCountdown', []],
                                    ['ack', 'start_countdown', {'ok': False, 'code': 'auth', 'error': 'You are logged out.'}]])
        assert 'conn-auth' in el(out, 'conn-banner')['classes']
        out = run(tmp_path, cfg(), [['call', 'startCountdown', []],
                                    ['ack', 'start_countdown', {'ok': False, 'code': 'invalid',
                                                                'error': 'There is no match to start'}]])
        assert 'Start NOT sent: There is no match to start' in el(out, 'ipad-toast-text')['text']
        assert not posts(out, '/api/display/mode')

    def test_overtime_and_time_up(self, tmp_path):
        expired = state(started_ms=NOW - 70_000, duration=60)
        out = run(tmp_path, cfg(team1Score=2, team2Score=2), [], responses={'/api/display/state': expired})
        assert el(out, 'ipad-clock')['text'] == 'OVERTIME'
        assert 'clock-overtime' in el(out, 'ipad-clock')['classes']
        out = run(tmp_path, cfg(team1Score=3, team2Score=2), [], responses={'/api/display/state': expired})
        assert el(out, 'ipad-clock')['text'] == 'TIME'

    def test_golden_point_prompt_says_overtime(self, tmp_path):
        """Level at time-up, then a point: the prompt carries the OVERTIME badge
        even if the monitor's message forgot to say so."""
        expired = state(started_ms=NOW - 70_000, duration=60)
        out = run(tmp_path, cfg(team1Score=2, team2Score=2), [
            ['call', 'renderClock', []],
            ['event', 'winner_pending', {'match_id': 10, 'tournament_id': 1, 'team1_score': 3, 'team2_score': 2,
                                         'winner_id': 101, 'winner_name': 'Delta Force', 'is_overtime': False}],
        ], responses={'/api/display/state': expired})
        assert el(out, 'overtime-badge')['display'] == 'inline-block'
        assert el(out, 'confirm-winner-name')['text'] == 'Delta Force'

    def test_clock_follows_start_and_display_updates(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'start_countdown', {'tournament_id': 1, 'timer_duration': 30}],
            ['eval', "document.getElementById('ipad-clock').textContent"],
            ['advance', 4_000 + 12_000],
            ['call', 'renderClock', []],
            ['eval', "document.getElementById('ipad-clock').textContent"],
            # The match was switched: the server stopped the clock
            ['event', 'display_update', state(mode='waiting')],
        ], responses={'/api/display/state': {'__status': 503}})
        assert out['evals'] == ['3-2-1', '0:18']
        assert el(out, 'ipad-clock')['text'] == '1:00'


# ---------------------------------------------------------------- tournament outcome (C4)

@needs_node
class TestOutcome:
    def test_finished_tournament(self, tmp_path):
        outcome = {'tournament_id': 1, 'finished': True, 'champion': {'id': 7, 'name': 'Gamma Rays'},
                   'runner_up': {'id': 8, 'name': 'Omega'}, 'standings': [], 'waiting_for': None,
                   'message': 'Tournament complete'}
        config = cfg(currentMatchId=None, team1Id=None, team2Id=None, team1Name='', team2Name='',
                     hasTeam1=False, hasTeam2=False)
        out = run(tmp_path, config, [['call', 'startCountdown', []], ['call', 'setMode', ['winner']]],
                  responses={'/display/outcome/1': outcome, '/api/display/mode': {'mode': 'winner'}})
        assert el(out, 'tournament-banner-title')['text'] == 'Tournament complete – Champion: Gamma Rays'
        assert 'd-none' not in el(out, 'tournament-banner')['classes']
        assert el(out, 'start-match-btn')['disabled'] and el(out, 'win-btn-1-wrap')['disabled']
        assert 'd-none' in el(out, 'score-section')['classes']
        assert 'd-none' not in el(out, 'mode-winner')['classes']
        assert not emitted(out, 'start_countdown')
        assert posts(out, '/api/display/mode')[0]['body'] == {'mode': 'winner', 'tournament_id': 1,
                                                              'winner_team_id': 7}
        assert el(out, 'current-mode-badge')['text'] == 'Champion'

    def test_waiting_for_next_round(self, tmp_path):
        outcome = {'finished': False, 'champion': None, 'waiting_for': 'next_swiss_round',
                   'message': 'Round 2 finished – an admin must generate the next Swiss round'}
        config = cfg(currentMatchId=None, team1Id=None, team2Id=None, team1Name='', team2Name='')
        out = run(tmp_path, config, [], responses={'/display/outcome/1': outcome})
        assert el(out, 'tournament-banner-title')['text'] == 'Waiting for the next step'
        assert el(out, 'tournament-banner-text')['text'].startswith(
            'Round 2 finished – an admin must generate the next Swiss round')
        assert 'Admin page' in el(out, 'tournament-banner-text')['text']

    def test_messages_read_as_sentences(self, tmp_path):
        config = cfg(currentMatchId=None, team1Id=None, team2Id=None, team1Name='', team2Name='')
        outcome = {'finished': False, 'champion': None, 'waiting_for': 'next_swiss_round',
                   'message': 'Round 1 finished – an admin must generate the next Swiss round '
                              '(Admin > tournament > Next Swiss Round)'}
        out = run(tmp_path, config, [], responses={'/display/outcome/1': outcome})
        assert el(out, 'tournament-banner-text')['text'] == (
            'Round 1 finished – an admin must generate the next Swiss round (Admin > tournament > Next Swiss Round). '
            'Open the Admin page to do it, then come back here.')
        tied = {'finished': True, 'champion': None, 'waiting_for': None,
                'message': 'Tournament complete – A and B are tied for first. Decide the winner (e.g. a tiebreak match).'}
        out = run(tmp_path, config, [], responses={'/display/outcome/1': tied})
        assert el(out, 'tournament-banner-title')['text'] == 'Tournament complete'
        assert el(out, 'tournament-banner-text')['text'].startswith(
            'Tournament complete – A and B are tied for first. Decide the winner (e.g. a tiebreak match). Show')
        assert 'd-none' in el(out, 'mode-winner')['classes']

    def test_live_match_hides_the_banner(self, tmp_path):
        out = run(tmp_path, cfg(), [], responses={'/display/outcome/1': {'finished': False, 'waiting_for': None}})
        assert 'd-none' in el(out, 'tournament-banner')['classes']
        assert not el(out, 'start-match-btn')['disabled']


# ---------------------------------------------------------------- TV display tiles (L5.0, L1.3d)

@needs_node
class TestModeTiles:
    def test_waiting_tile_names_what_the_tv_shows(self, tmp_path):
        out = run(tmp_path, cfg(), [['timers']])
        assert el(out, 'waiting-info')['text'] == 'Shows: Delta Force vs Zeta'

    def test_no_switch_suggestion_when_tv_is_on_scoreboard(self, tmp_path):
        out = run(tmp_path, cfg(), [['timers']], responses={'/api/display/state': state(mode='scoreboard')})
        assert el(out, 'smart-suggestion')['display'] == 'none'
        out = run(tmp_path, cfg(), [['timers']], responses={'/api/display/state': state(mode='waiting')})
        assert el(out, 'smart-suggestion')['display'] == 'flex'
        assert el(out, 'suggestion-text')['text'] == 'Match ready – switch the TVs to the scoreboard?'


# ---------------------------------------------------------------- TVs (C5, V5.8, V0.12)

def tv(code, tournament_id=None, online=True, name=None):
    return {'code': code, 'tournament_id': tournament_id, 'tournament_name': name, 'online': online,
            'is_active': True, 'last_seen': None}


@needs_node
class TestTVs:
    def test_chips_show_online_state_and_drop_moved_tvs(self, tmp_path):
        out = run(tmp_path, cfg(), [], responses={'/api/tv/sessions': [
            tv('AAAAAA', 1), tv('BBBBBB', 1, online=False), tv('MOVED1', 2, name='Swiss Open')]},
            localStorage={'connectedTVs_1': json.dumps(['BBBBBB', 'MOVED1', 'GONE99'])})
        html = el(out, 'tv-list')['html']
        assert 'AAAAAA' in html and 'BBBBBB' in html
        assert 'MOVED1' not in html and 'GONE99' not in html
        chips = re.findall(r'<div class="tv-chip ([^"]*)" data-code="(\w+)">.*?<span class="tv-state">(\w+)</span>',
                           html, re.S)
        assert {(code, state_.strip()) for _, code, state_ in chips} == {('AAAAAA', 'Online'), ('BBBBBB', 'Offline')}
        assert 'TV MOVED1 now shows Swiss Open' in el(out, 'ipad-toast-text')['text']

    def test_add_tv_from_another_tournament_asks_then_forces(self, tmp_path):
        out = run(tmp_path, cfg(), [['set', 'tv-code-input', 'ng7nd7'], ['call', 'addTV', []]],
                  responses={'/api/tv/sessions': [tv('NG7ND7', 2, name='Swiss Open')],
                             '/api/tv/NG7ND7/control': {'success': True, 'tv_session': tv('NG7ND7', 1)}})
        assert out['confirms'] == ['TV NG7ND7 is showing Swiss Open. Move it to this tournament?']
        assert posts(out, '/api/tv/NG7ND7/control')[0]['body'] == {
            'connected': True, 'tournament_id': 1, 'redirect_to_live': True, 'force': True}
        out = run(tmp_path, cfg(), [['set', 'tv-code-input', 'NG7ND7'], ['call', 'addTV', []]],
                  responses={'/api/tv/sessions': [tv('NG7ND7', 2, name='Swiss Open')]}, confirmAnswer=False)
        assert not posts(out, '/api/tv/NG7ND7/control')

    def test_server_409_asks_and_resends_with_force(self, tmp_path):
        refusal = {'__status': 409, 'code': 'tv_in_use', 'error': 'TV ABC123 is showing Cup B. Move it to this tournament?',
                   'current_tournament_id': 2, 'current_tournament_name': 'Cup B'}
        out = run(tmp_path, cfg(), [['set', 'tv-code-input', 'ABC123'], ['call', 'addTV', []]],
                  responses={'/api/tv/ABC123/control': [{'__seq': refusal},
                                                        {'__seq': {'success': True, 'tv_session': tv('ABC123', 1)}}]})
        assert out['confirms'] == ['TV ABC123 is showing Cup B. Move it to this tournament?']
        bodies = [f['body'] for f in posts(out, '/api/tv/ABC123/control')]
        assert [b.get('force', False) for b in bodies] == [False, True]
        assert 'ABC123' in el(out, 'tv-list')['html']

    def test_unknown_code(self, tmp_path):
        out = run(tmp_path, cfg(), [['set', 'tv-code-input', 'ZZZZZZ'], ['call', 'addTV', []]],
                  responses={'/api/tv/ZZZZZZ/control': {'__status': 404, 'error': 'TV not found'}})
        assert el(out, 'ipad-toast-text')['text'] == 'No TV with code ZZZZZZ. Check the code on the TV screen.'
        assert 'ZZZZZZ' not in el(out, 'tv-list')['html']

    def test_discover_skips_offline_and_other_tournaments(self, tmp_path):
        out = run(tmp_path, cfg(), [['call', 'discoverTVs', []]], responses={
            '/api/tv/sessions?tournament_id=1': [tv('ONLINE', None), tv('DEADTV', None, online=False)],
            '/api/tv/ONLINE/control': {'success': True, 'tv_session': tv('ONLINE', 1)}})
        assert [f['url'] for f in posts(out, '/api/tv/')] == ['/api/tv/ONLINE/control']
        assert 'Added ONLINE' in el(out, 'ipad-toast-text')['text']

    def test_paired_unassigned_tv_is_put_on_this_tournament(self, tmp_path):
        out = run(tmp_path, cfg(serverTVCode='QQ8KJR', serverTVUnassigned=True), [],
                  responses={'/api/tv/sessions': [tv('QQ8KJR', None)],
                             '/api/tv/QQ8KJR/control': {'success': True, 'tv_session': tv('QQ8KJR', 1)}})
        assert posts(out, '/api/tv/QQ8KJR/control')[0]['body']['tournament_id'] == 1
        out = run(tmp_path, cfg(serverTVCode='QQ8KJR', serverTVUnassigned=False), [],
                  responses={'/api/tv/sessions': [tv('QQ8KJR', 1)]})
        assert not posts(out, '/api/tv/')


# ---------------------------------------------------------------- remote page confirm (V0.4)

@needs_node
def test_remote_page_confirm_shows_errors(app, authenticated_client, tmp_path):
    with app.app_context():
        tid = make()
        m = Match.query.filter_by(tournament_id=tid, is_current=True).first()
        mid, t1, t2 = m.id, m.team1_id, m.team2_id
        match_json = m.to_dict()
    html = page(authenticated_client, f'/input/tournament/{tid}/remote')
    scripts = re.findall(r'<script>(.*?)</script>', html, re.S)
    script = tmp_path / 'remote.js'
    script.write_text(scripts[-1])
    pending = {'match_id': mid, 'tournament_id': tid, 'team1_score': 3, 'team2_score': 1,
               'winner_id': t1, 'winner_name': 'A', 'is_overtime': False}
    out = run(tmp_path, {'tournamentId': tid}, [
        ['event', 'winner_pending', pending],
        ['call', 'confirmWinner', []],
    ], responses={f'/api/match/{mid}/complete': {'__status': 400, 'error': 'Match is already completed'},
                  f'/api/match/{mid}': match_json}, script=script)
    assert 'active' in el(out, 'confirm-overlay')['classes']
    assert el(out, 'confirm-error')['text'].startswith('Winner NOT saved: Match is already completed')
    # Level scores: nothing to confirm on this page
    out = run(tmp_path, {'tournamentId': tid}, [
        ['event', 'winner_pending', dict(pending, team1_score=2, team2_score=2, winner_id=None)],
        ['call', 'confirmWinner', []],
    ], responses={f'/api/match/{mid}': match_json}, script=script)
    assert el(out, 'confirm-winner-btn')['display'] == 'none'
    assert not posts(out, f'/api/match/{mid}/complete')
    assert t2
